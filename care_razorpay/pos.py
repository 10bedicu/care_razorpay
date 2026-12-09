"""Razorpay POS: push an invoice amount to a terminal, follow it, record it.

Vendor calls are made outside every transaction and lock. Every change to a
payment after its row exists is made under ``locked_pos_payment`` in a
top-level (durable) transaction, so the browser, the poller and a cashier's
cancel can never both record one payment. Callers must therefore not wrap these
functions in a transaction: a durable block inside one raises.
"""

import logging
import time
from contextlib import contextmanager
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from django.core.cache import cache
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import F, Q
from rest_framework import status as http_status
from rest_framework.exceptions import APIException

from care.emr.locks.billing import InvoiceLock
from care.emr.models.invoice import Invoice
from care.emr.models.payment_reconciliation import PaymentReconciliation
from care.emr.resources.account.sync_items import rebalance_account_task
from care.emr.resources.invoice.spec import InvoiceStatusOptions
from care.emr.resources.payment_reconciliation.spec import (
    PaymentReconciliationKindOptions,
)
from care.utils.lock import Lock, ObjectLocked
from care.utils.time_util import care_now
from care_razorpay import abdm_compat
from care_razorpay.locks import lock_row
from care_razorpay.models import RazorpayCapturedPayment, RazorpayPOSPayment
from care_razorpay.pos_credentials import pos_credentials
from care_razorpay.reconciliation import invoice_outstanding, record_payment
from care_razorpay.settings import plugin_settings as settings
from care_razorpay.utils import ezetap

logger = logging.getLogger(__name__)

Status = RazorpayPOSPayment.Status
CancelSource = RazorpayPOSPayment.CancelSource
ACTIVE = RazorpayPOSPayment.ACTIVE
CLOSED = RazorpayPOSPayment.CLOSED
CENT = Decimal("0.01")

# who asks for a status: the browser gets a shorter read timeout and backs off
# while the vendor is down; the poller always asks
HTTP = "http"
CELERY = "celery"

HTTP_STATUS_READ_TIMEOUT = 4
# seconds the browser leaves the vendor alone after it failed to answer
VENDOR_BACKOFF = 20
# a row still initiating this long after it was created lost its push answer
INITIATING_STALE = 60
# how often a closed, watched row is asked about
WATCH_INTERVAL = 60
# how often a payment that could not be recorded is tried again
SETTLE_RETRY_INTERVAL = 300
# how often an unanswered cancel is sent again
CANCEL_RETRY_INTERVAL = 20
# no new cancel this long after the vendor took one or said the customer is paying
IN_FLIGHT_WAIT = 120
# from this failure on, the terminal is freed and the write is pared down
SETTLE_FAILURE_LIMIT = 3
PUSH_RECORD_ATTEMPTS = 3
PUSH_RECORD_RETRY_SECONDS = 0.2
# rows moved per rule and call of advance_clock
CLOCK_BATCH = 100

# poller
TICK_BUDGET = 8
LIVE_BUDGET = 6
LIVE_LIMIT = 40
WATCHED_LIMIT = 10
SETTLE_RETRY_LIMIT = 10
TRANSPORT_FAILURE_LIMIT = 2
POLL_LOCK_KEY = "razorpay:poll_pos_payments"
POLL_LOCK_TIMEOUT = 30

VENDOR_DOWN_KEY = "razorpay:pos:vendor_down"
MISSING_CREDENTIALS_KEY = "razorpay:pos:credentials_missing_logged"

# refusals (POSError.code)
TERMINAL_INACTIVE = "terminal_inactive"
TERMINAL_NOT_FOUND = "terminal_not_found"
MODE_NOT_SUPPORTED = "mode_not_supported"
POS_NOT_CONFIGURED = "pos_not_configured"
ABDM_ORDER_OPEN = "abdm_order_open"
INVOICE_NOT_COLLECTIBLE = "invoice_not_collectible"
UNRECORDED_PAYMENT = "unrecorded_payment"
AMOUNT_INVALID = "amount_invalid"
AMOUNT_EXCEEDS_OUTSTANDING = "amount_exceeds_outstanding"
TERMINAL_BUSY = "terminal_busy"
INVOICE_BUSY = "invoice_busy"
PUSH_IN_PROGRESS = "push_in_progress"
VENDOR_UNREACHABLE = "vendor_unreachable"

# RazorpayPOSPayment.error_code values of our own (the push refusals are
# ezetap.REJECTION_CODES values and ezetap.VENDOR_REJECTED)
PUSH_UNCONFIRMED = ezetap.PUSH_UNCONFIRMED
PAYMENT_DECLINED = ezetap.PAYMENT_DECLINED
PAYMENT_IN_PROGRESS = ezetap.PAYMENT_IN_PROGRESS
TIMED_OUT = "timed_out"
EXPIRED_UNCONFIRMED = "expired_unconfirmed"
SETTLEMENT_FAILED = "settlement_failed"
SETTLEMENT_CONFLICT = "settlement_conflict"

# review reasons (one per line of RazorpayPOSPayment.review_reason); the
# reconciliation writer adds sentences of its own after these
REQUEST_MISMATCH = "request_mismatch"
REQUEST_NOT_FOUND = "request_not_found"
ALREADY_RECORDED = "already_recorded"
PAID_AFTER_CLOSE = "paid_after_close"
REFERENCE_MISMATCH = "reference_mismatch"
VENDOR_AMOUNT_MISSING = "vendor_amount_missing"
VENDOR_AMOUNT_DIFFERS = "vendor_amount_differs"
TIP_OR_CASHBACK = "tip_or_cashback"
CURRENCY_NOT_INR = "currency_not_inr"
MESSAGE_CODE_UNEXPECTED = "message_code_unexpected"
MODE_DIFFERS = "mode_differs"
PAYMENT_MODE_UNKNOWN = "payment_mode_unknown"
TXN_ID_MISSING = "txn_id_missing"
# logged at ERROR, once per row
MONEY_AT_RISK = frozenset(
    {PUSH_UNCONFIRMED, EXPIRED_UNCONFIRMED, SETTLEMENT_FAILED, SETTLEMENT_CONFLICT}
)
# what the reconciliation note says for the reasons found at settlement
REVIEW_NOTES = {
    PAID_AFTER_CLOSE: "the terminal reported the payment after CARE closed the request",
    REFERENCE_MISMATCH: "the terminal reported another reference for the payment",
    VENDOR_AMOUNT_MISSING: (
        "the terminal did not report the amount paid, so the amount requested "
        "was recorded"
    ),
    VENDOR_AMOUNT_DIFFERS: "the terminal reported an amount other than the one requested",
    TIP_OR_CASHBACK: "the terminal reported a tip or cashback",
    CURRENCY_NOT_INR: "the terminal reported a currency other than INR",
    MESSAGE_CODE_UNEXPECTED: (
        "the terminal reported the payment without saying the transaction was done"
    ),
    MODE_DIFFERS: "the customer paid with another mode than the one requested",
    PAYMENT_MODE_UNKNOWN: (
        "the terminal did not report how the customer paid, so the payment was "
        "recorded as paid by debit card"
    ),
    TXN_ID_MISSING: (
        "the terminal reported no transaction id, so the request id was recorded"
    ),
}
TXN_DONE = "P2P_DEVICE_TXN_DONE"
INR = "INR"
# the vendor's own summary of a status: kept for review, decides nothing
ABSTRACT_STATUS = "abstract_status"

PUSH_FAILURE_DETAILS = {
    "credentials_rejected": "The POS service did not accept the credentials.",
    "terminal_not_registered": "The POS service does not know this terminal.",
    "mode_not_enabled": "This payment mode is not enabled for the terminal.",
    "amount_rejected": "The POS service did not accept the amount.",
    "terminal_offline": "The terminal is not reachable. Check that it is on and online.",
    "terminal_busy_at_vendor": (
        "The terminal is showing another payment request. Finish or cancel it "
        "on the terminal first."
    ),
    ezetap.VENDOR_REJECTED: "The POS service refused the request.",
    VENDOR_UNREACHABLE: "The POS service could not be reached; nothing was sent.",
}

# _refresh outcomes
SKIPPED = "skipped"
ANSWERED = "answered"
UNREACHABLE = "unreachable"
POLL_FAILED = "poll_failed"


class POSError(APIException):
    """A refused POS request, rendered as ``{code, detail, field?, payment?}``.

    ``payment`` is the RazorpayPOSPayment the refusal is about (the blocking
    one, or the one whose push failed); the API embeds it as a full record.
    """

    status_code = http_status.HTTP_400_BAD_REQUEST

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        status_code: int = http_status.HTTP_400_BAD_REQUEST,
        field: str | None = None,
        payment: RazorpayPOSPayment | None = None,
    ):
        super().__init__(detail=detail, code=code)
        self.code = code
        self.status_code = status_code
        self.field = field
        self.payment = payment

    def body(self, render_payment=None) -> dict:
        data = {"code": self.code, "detail": str(self.detail)}
        if self.field:
            data["field"] = self.field
        if self.payment is not None and render_payment is not None:
            data["payment"] = render_payment(self.payment)
        return data


class _SettlementConflictError(Exception):
    """The vendor transaction is already recorded for another POS payment."""


class _NothingToLinkError(Exception):
    """Credited before under this reference, but no reconciliation to link."""


@contextmanager
def locked_pos_payment(pk):
    """The payment, locked until the enclosing top-level transaction commits.

    Related rows come through the join only: the default managers hide a
    soft-deleted terminal, which must still be settled on.
    """
    with transaction.atomic(durable=True):
        yield lock_row(
            RazorpayPOSPayment.objects.select_related(
                "invoice__account",
                "invoice__facility",
                "terminal__location",
                "created_by",
            ),
            pk,
        )


def get_payment(pk) -> RazorpayPOSPayment:
    return RazorpayPOSPayment.objects.select_related(
        "invoice",
        "terminal__location",
        "created_by",
        "cancelled_by",
        "reconciliation",
    ).get(pk=pk)


def _seconds(value) -> timedelta:
    return timedelta(seconds=value)


def status_key(row) -> str:
    return f"razorpay:pos:status:{row.external_id}"


def cancel_key(row) -> str:
    return f"razorpay:pos:cancel:{row.external_id}"


def vendor_reachable() -> bool:
    return not cache.get(VENDOR_DOWN_KEY)


def _vendor_answered() -> None:
    cache.delete(VENDOR_DOWN_KEY)


def _vendor_down() -> None:
    cache.set(VENDOR_DOWN_KEY, 1, VENDOR_BACKOFF)


def timeout_at(row):
    """When a pushed payment still waiting is cancelled."""
    if not row.pushed_at:
        return None
    return row.pushed_at + _seconds(settings.RAZORPAY_POS_PAYMENT_TIMEOUT)


def can_cancel(row) -> bool:
    # the vendor reported it paid: it is to be recorded, not withdrawn
    if row.error_code == SETTLEMENT_FAILED:
        return False
    return row.status == Status.PUSHED or (
        row.status == Status.UNKNOWN and bool(row.p2p_request_id)
    )


def pollable(row, now=None) -> bool:
    """Whether a status call about the row could still change it."""
    if not row.p2p_request_id or row.status == Status.PAID:
        return False
    if row.status in ACTIVE or row.error_code == SETTLEMENT_FAILED:
        return True
    return bool(row.watch_until and row.watch_until > (now or care_now()))


def unrecorded_payment(invoice) -> RazorpayPOSPayment | None:
    """A payment on the invoice that the vendor reported but CARE could not record."""
    return (
        RazorpayPOSPayment.objects.filter(invoice=invoice, error_code=SETTLEMENT_FAILED)
        .exclude(status=Status.PAID)
        .select_related("invoice", "terminal")
        .order_by("created_date")
        .first()
    )


def active_payment(invoice) -> RazorpayPOSPayment | None:
    return RazorpayPOSPayment.objects.filter(invoice=invoice, status__in=ACTIVE).first()


def blocked_code(invoice) -> str | None:
    """Why no POS payment can be started on the invoice now, if anything says so."""
    if abdm_compat.scan_pay_order_open(invoice):
        return ABDM_ORDER_OPEN
    if unrecorded_payment(invoice):
        return UNRECORDED_PAYMENT
    return None


def default_amount(invoice) -> Decimal:
    """The amount a new payment asks for when none is given: the outstanding, floored."""
    return invoice_outstanding(invoice).quantize(CENT, rounding=ROUND_DOWN)


def has_active_payments(facility_id) -> bool:
    """Whether any payment of the facility still holds a terminal."""
    advance_clock(Q(invoice__facility_id=facility_id))
    return RazorpayPOSPayment.objects.filter(
        invoice__facility_id=facility_id, status__in=ACTIVE
    ).exists()


def _flag(row, reason: str) -> None:
    if not row.flag_for_review(reason):
        return
    logger.log(
        logging.ERROR if reason in MONEY_AT_RISK else logging.WARNING,
        "POS payment %s needs review: %s",
        row.external_id,
        reason,
    )


def _close(row, status: str, now) -> None:
    row.status = status
    row.closed_at = now
    # a late success is still recorded, for review
    row.watch_until = now + _seconds(settings.RAZORPAY_POS_WATCH_GRACE)


# --- time-based releases ----------------------------------------------------


def _push_went_quiet(row, now) -> None:
    row.status = Status.UNKNOWN
    row.error_code = PUSH_UNCONFIRMED
    _flag(row, PUSH_UNCONFIRMED)


def _unconfirmed_push_expired(row, now) -> None:
    # no request id: nothing can be asked about or cancelled
    row.status = Status.EXPIRED
    row.error_code = PUSH_UNCONFIRMED
    row.closed_at = now
    _flag(row, PUSH_UNCONFIRMED)


def _hold_expired(row, now) -> None:
    row.status = Status.EXPIRED
    if row.error_code != SETTLEMENT_FAILED:
        row.error_code = EXPIRED_UNCONFIRMED
    row.closed_at = now
    row.watch_until = now + _seconds(settings.RAZORPAY_POS_WATCH_HARD_CAP)
    _flag(row, EXPIRED_UNCONFIRMED)


def _clock_rules(now):
    hold_cap = now - _seconds(settings.RAZORPAY_POS_HOLD_HARD_CAP)
    return (
        (
            Q(
                status=Status.INITIATING,
                created_date__lte=now - _seconds(INITIATING_STALE),
            ),
            _push_went_quiet,
        ),
        (
            Q(
                status=Status.UNKNOWN,
                p2p_request_id="",
                created_date__lte=now - _seconds(settings.RAZORPAY_POS_PAYMENT_TIMEOUT),
            ),
            _unconfirmed_push_expired,
        ),
        (
            Q(status__in=ACTIVE)
            & ~Q(p2p_request_id="")
            & (
                Q(pushed_at__lte=hold_cap)
                | Q(pushed_at__isnull=True, created_date__lte=hold_cap)
            ),
            _hold_expired,
        ),
    )


def advance_clock(scope: Q | None = None, now=None) -> int:
    """Make the time-based changes due on the rows in ``scope``.

    Needs no vendor and no credentials, so a terminal is never held for good,
    whether or not anything polls. A row another writer has locked is left for
    the next call, which re-reads it. Returns the number of rows changed.
    """
    now = now or care_now()
    scope = scope or Q()
    changed = 0
    for condition, change in _clock_rules(now):
        due = list(
            RazorpayPOSPayment.objects.filter(scope, condition)
            .order_by("created_date")
            .values_list("pk", flat=True)[:CLOCK_BATCH]
        )
        for pk in due:
            with transaction.atomic():
                row = (
                    RazorpayPOSPayment.objects.select_for_update(
                        skip_locked=True, no_key=True
                    )
                    .filter(condition, pk=pk)
                    .first()
                )
                if row is None:
                    continue
                change(row, now)
                row.save()
                changed += 1
    return changed


# --- create -----------------------------------------------------------------


def create(user, invoice, terminal, amount=None, mode: str | None = None):
    """Start a payment on a terminal and push it.

    The row is committed before the vendor is called, so whatever happens to
    the push there is a row to account for it. Returns the row (pushed, or
    unknown when the push may have landed); raises POSError when refused, or
    when the vendor provably queued nothing (the failed row is attached).
    """
    # before its state: another facility's terminal is as unknown as a missing one
    if terminal.facility_id != invoice.facility_id:
        raise POSError(
            TERMINAL_NOT_FOUND,
            "Terminal not found.",
            status_code=http_status.HTTP_404_NOT_FOUND,
            field="terminal",
        )
    if terminal.deleted or not terminal.is_active:
        raise POSError(
            TERMINAL_INACTIVE, "This terminal is not active.", field="terminal"
        )
    mode = mode or terminal.default_mode
    if mode not in terminal.modes:
        raise POSError(
            MODE_NOT_SUPPORTED,
            f"This terminal does not take {mode} payments.",
            field="mode",
        )
    creds = pos_credentials(invoice.facility_id)
    if creds is None:
        raise POSError(
            POS_NOT_CONFIGURED, "Razorpay POS is not set up for this facility."
        )
    blocked = abdm_compat.scan_pay_blocked_message(invoice)
    if blocked:
        raise POSError(
            ABDM_ORDER_OPEN, blocked, status_code=http_status.HTTP_409_CONFLICT
        )

    now = care_now()
    advance_clock(Q(invoice_id=invoice.pk) | Q(terminal_id=terminal.pk), now)
    _cancel_stale_blocker(invoice, terminal, now)
    row = _insert(user, invoice, terminal, amount, mode)

    try:
        outcome = ezetap.push(
            creds,
            device_id=terminal.device_id,
            amount=row.amount,
            reference=row.reference,
            invoice_number=row.invoice.number or "",
            mode=row.mode,
            account_label=terminal.account_label,
        )
    except ezetap.POSUnreachable as exc:
        _vendor_down()
        outcome = exc
    else:
        _vendor_answered()

    row = _record_push(row.pk, outcome)
    if row.status == Status.FAILED:
        raise POSError(
            row.error_code,
            row.error_message
            or PUSH_FAILURE_DETAILS.get(row.error_code, "The push was refused."),
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE
            if row.error_code == VENDOR_UNREACHABLE
            else http_status.HTTP_422_UNPROCESSABLE_ENTITY,
            payment=row,
        )
    return row


def _cancel_stale_blocker(invoice, terminal, now) -> None:
    # without celery nothing else would send the auto-cancel for it
    if not vendor_reachable():
        return
    blocker = (
        RazorpayPOSPayment.objects.filter(Q(invoice=invoice) | Q(terminal=terminal))
        .filter(
            status__in=ACTIVE,
            pushed_at__lte=now - _seconds(settings.RAZORPAY_POS_PAYMENT_TIMEOUT),
        )
        .exclude(p2p_request_id="")
        .first()
    )
    if blocker is None:
        return
    try:
        _refresh(blocker.pk, HTTP)
    except Exception as exc:
        # the create itself must not fail on the blocker's account
        logger.warning(
            "POS payment %s: kicking it before a new push failed: %s",
            blocker.external_id,
            type(exc).__name__,
        )


def _checked_amount(amount, outstanding: Decimal) -> Decimal:
    if amount is None:
        value = outstanding.quantize(CENT, rounding=ROUND_DOWN)
    else:
        try:
            value = Decimal(str(amount).strip())
        except (InvalidOperation, ValueError):
            value = None
    invalid = POSError(
        AMOUNT_INVALID,
        "Enter an amount above zero with at most two decimals.",
        field="amount",
    )
    if value is None or not value.is_finite() or value <= 0:
        raise invalid
    try:
        if value != value.quantize(CENT):
            raise invalid
    except InvalidOperation:
        raise invalid from None
    if value > outstanding:
        raise POSError(
            AMOUNT_EXCEEDS_OUTSTANDING,
            f"The amount is more than the {outstanding:.2f} due on this invoice.",
            field="amount",
        )
    return value.quantize(CENT)


def _new_row(**fields) -> RazorpayPOSPayment:
    return RazorpayPOSPayment.objects.create(**fields)


def _insert(user, invoice, terminal, amount, mode) -> RazorpayPOSPayment:
    try:
        with InvoiceLock(invoice), transaction.atomic(durable=True):
            # a core writer holding the invoice gives 423 rather than a push
            # against a status that is about to change
            invoice = lock_row(
                Invoice.objects.select_related("facility", "account"), invoice.pk
            )
            if invoice.status != InvoiceStatusOptions.issued.value or invoice.is_refund:
                raise POSError(
                    INVOICE_NOT_COLLECTIBLE,
                    "Payments can only be collected on an issued invoice.",
                )
            unrecorded = unrecorded_payment(invoice)
            if unrecorded:
                raise POSError(
                    UNRECORDED_PAYMENT,
                    "An earlier POS payment on this invoice was taken but is not "
                    "recorded yet.",
                    status_code=http_status.HTTP_409_CONFLICT,
                    payment=unrecorded,
                )
            outstanding = invoice_outstanding(invoice)
            if outstanding <= 0:
                raise POSError(
                    INVOICE_NOT_COLLECTIBLE,
                    "Nothing is left to collect on this invoice.",
                )
            return _new_row(
                invoice=invoice,
                terminal=terminal,
                created_by=user,
                amount=_checked_amount(amount, outstanding),
                mode=mode,
            )
    except IntegrityError as exc:
        raise _busy(exc, invoice, terminal) from None


def _busy(exc: IntegrityError, invoice, terminal) -> Exception:
    message = str(exc)
    if "razorpay_pos_one_active_per_terminal" in message:
        blocker = (
            RazorpayPOSPayment.objects.filter(terminal=terminal, status__in=ACTIVE)
            .select_related("invoice")
            .first()
        )
        number = blocker.invoice.number if blocker else ""
        return POSError(
            TERMINAL_BUSY,
            f"This terminal is in use for invoice {number}."
            if number
            else "This terminal is in use.",
            status_code=http_status.HTTP_409_CONFLICT,
            field="terminal",
            payment=blocker,
        )
    if "razorpay_pos_one_active_per_invoice" in message:
        return POSError(
            INVOICE_BUSY,
            "A POS payment for this invoice is already in progress.",
            status_code=http_status.HTTP_409_CONFLICT,
            payment=active_payment(invoice),
        )
    return exc


def _record_push(pk, outcome) -> RazorpayPOSPayment:
    """Save what the push said. A row this fails on is moved on by advance_clock."""
    failure = ""
    for attempt in range(PUSH_RECORD_ATTEMPTS):
        if attempt:
            time.sleep(PUSH_RECORD_RETRY_SECONDS)
        try:
            with locked_pos_payment(pk) as row:
                _apply_push(row, outcome, care_now())
            return row
        except (DatabaseError, ObjectLocked) as exc:
            failure = type(exc).__name__
    logger.error(
        "POS payment %s: the push answer could not be saved (%s); vendor request %s",
        pk,
        failure,
        getattr(outcome, "request_id", "") or "none",
    )
    return get_payment(pk)


def _apply_push(row, outcome, now) -> None:
    unreachable = isinstance(outcome, ezetap.POSUnreachable)
    request_id = "" if unreachable else outcome.request_id
    if row.p2p_request_id or row.status not in (Status.INITIATING, Status.UNKNOWN):
        if row.status == Status.EXPIRED and request_id and not row.p2p_request_id:
            # expired while the answer was on its way: watch it for a payment
            row.p2p_request_id = request_id
            row.pushed_at = now
            row.watch_until = now + _seconds(settings.RAZORPAY_POS_WATCH_HARD_CAP)
            row.save()
        logger.warning(
            "POS payment %s: push answer arrived after the row moved on (%s)",
            row.external_id,
            row.status,
        )
        return
    if unreachable:
        if outcome.sent:
            _push_unconfirmed(row, now, "")
        else:
            _push_failed(row, now, VENDOR_UNREACHABLE)
    elif outcome.ok and request_id:
        row.status = Status.PUSHED
        row.p2p_request_id = request_id
        row.pushed_at = now
        row.vendor_message_code = outcome.message_code
        if row.error_code == PUSH_UNCONFIRMED:
            row.error_code = ""
    elif outcome.state == ezetap.FAILED:
        _push_failed(row, now, outcome.error, outcome.vendor_code, outcome.message)
    else:
        row.vendor_error_code = outcome.vendor_code
        row.error_message = outcome.message
        _push_unconfirmed(row, now, request_id)
    row.save()


def _push_failed(row, now, code, vendor_code="", message="") -> None:
    # provably nothing reached the terminal: no hold, no watch
    row.status = Status.FAILED
    row.error_code = code
    row.vendor_error_code = vendor_code
    row.error_message = message or PUSH_FAILURE_DETAILS.get(code, "")
    row.closed_at = now


def _push_unconfirmed(row, now, request_id) -> None:
    row.status = Status.UNKNOWN
    row.error_code = PUSH_UNCONFIRMED
    if request_id:
        row.p2p_request_id = request_id
        row.pushed_at = now
    _flag(row, PUSH_UNCONFIRMED)


# --- status -----------------------------------------------------------------


def refresh(pk, *, source: str = HTTP) -> RazorpayPOSPayment:
    """Bring the payment up to date, asking the vendor if it is due, and return it.

    At most one vendor call (a status, or a cancel that is due). The browser
    gets the stored state while the vendor is down or was asked recently.
    """
    _refresh(pk, source)
    return get_payment(pk)


def _refresh(pk, source: str) -> str:
    now = care_now()
    advance_clock(Q(pk=pk), now)
    row = RazorpayPOSPayment.objects.select_related(
        "invoice", "terminal__location"
    ).get(pk=pk)
    if not pollable(row, now) or (source == HTTP and not vendor_reachable()):
        return SKIPPED
    if _cancel_due(row, now):
        return _cancel_on_timeout(row, now)
    return _ask_status(row, source, now)


def _ask_status(row, source: str, now) -> str:
    read_timeout = (
        HTTP_STATUS_READ_TIMEOUT
        if source == HTTP
        else settings.RAZORPAY_POS_REQUEST_TIMEOUT
    )
    # claimed for longer than the call can take, so a slow vendor is never
    # asked twice at once about one payment; a row another writer holds is
    # having an answer applied right now
    if not cache.add(
        status_key(row), 1, ezetap.CONNECT_TIMEOUT + read_timeout + 2
    ) or not _mark_polled(row.pk, now):
        return SKIPPED
    creds = _credentials(row)
    if creds is None:
        return SKIPPED
    try:
        result = ezetap.status(
            creds,
            request_id=row.p2p_request_id,
            expected_reference=row.reference,
            read_timeout=read_timeout,
        )
    except ezetap.POSUnreachable:
        _vendor_down()
        return UNREACHABLE
    _vendor_answered()
    cache.set(status_key(row), 1, settings.RAZORPAY_POS_STATUS_MIN_INTERVAL)
    if apply(row.pk, result):
        # as core does after recording a payment; a celery rebalance holding the
        # account would otherwise turn the cashier's balance update into a 423
        _rebalance(row.invoice.account_id)
    return ANSWERED


def _credentials(row):
    creds = pos_credentials(row.invoice.facility_id)
    if creds is None and cache.add(
        MISSING_CREDENTIALS_KEY, 1, settings.RAZORPAY_POS_POLL_INTERVAL
    ):
        logger.warning("POS credentials missing; open payments are not checked")
    return creds


def _mark_polled(pk, now) -> bool:
    try:
        with transaction.atomic():
            lock_row(RazorpayPOSPayment.objects.only("pk"), pk)
            RazorpayPOSPayment.objects.filter(pk=pk).update(last_polled_at=now)
    except ObjectLocked:
        return False
    return True


def _rebalance(account_id) -> None:
    try:
        rebalance_account_task(account_id)
    except Exception as exc:
        logger.warning(
            "Rebalancing account %s after a POS payment failed (%s); queued instead",
            account_id,
            type(exc).__name__,
        )
    else:
        return
    try:
        rebalance_account_task.delay(account_id)
    except Exception as exc:
        logger.error(
            "Account %s could not be rebalanced after a POS payment: %s",
            account_id,
            type(exc).__name__,
        )


def apply(pk, result: ezetap.POSResult, now=None) -> bool:
    """Apply a status answer under the row lock; True when it recorded the payment.

    The only writer after the push besides advance_clock. A row another writer
    holds is left alone: that writer is applying an answer of its own.
    """
    now = now or care_now()
    try:
        with locked_pos_payment(pk) as row:
            return _apply(row, result, now)
    except ObjectLocked:
        logger.info("POS payment %s is being updated elsewhere; skipped", pk)
        return False


def _apply(row, result, now) -> bool:
    if row.status == Status.PAID or not row.p2p_request_id:
        return False
    state = result.state
    if state == ezetap.MISMATCH:
        # an answer about another request: never settles anything
        _flag(row, REQUEST_MISMATCH)
        row.save()
        return False
    if state == ezetap.ERROR:
        return False
    row.last_status_at = now
    if result.message_code:
        row.vendor_message_code = result.message_code
    if result.details.get(ABSTRACT_STATUS):
        row.vendor_data = {
            **row.vendor_data,
            ABSTRACT_STATUS: result.details[ABSTRACT_STATUS],
        }
    if state == ezetap.PAID:
        return _settle(row, result, now)
    if row.status in ACTIVE:
        _apply_to_active(row, result, now)
    # a closed row is watched for a late payment only
    row.save()
    return False


def _apply_to_active(row, result, now) -> None:
    state = result.state
    if state == ezetap.PENDING:
        if row.status == Status.UNKNOWN:
            row.status = Status.PUSHED
            if row.error_code == PUSH_UNCONFIRMED:
                row.error_code = ""
    elif state == ezetap.NOT_FOUND:
        grace_ends = (row.pushed_at or row.created_date) + _seconds(
            settings.RAZORPAY_POS_NOT_FOUND_GRACE
        )
        if row.status != Status.UNKNOWN and now >= grace_ends:
            row.status = Status.UNKNOWN
            _flag(row, REQUEST_NOT_FOUND)
    elif state in (ezetap.FAILED, ezetap.REVERSED):
        row.error_code = PAYMENT_DECLINED
        row.vendor_error_code = result.vendor_code
        row.error_message = result.message
        _close(row, Status.FAILED, now)
    elif state == ezetap.CANCELLED:
        row.cancel_source = row.cancel_source or CancelSource.TERMINAL
        _close(row, Status.CANCELLED, now)
    elif state == ezetap.EXPIRED:
        _close(row, Status.EXPIRED, now)


# --- settlement -------------------------------------------------------------


def _paid_amount(row, result) -> tuple[Decimal, list[str]]:
    if result.amount is None:
        return row.amount, [VENDOR_AMOUNT_MISSING]
    if result.amount != row.amount:
        return result.amount, [VENDOR_AMOUNT_DIFFERS]
    return result.amount, []


def _paid_mode(row, result) -> str:
    # "ALL" is not a way to pay; the customer's choice is unknown then
    return result.payment_mode or ("" if row.mode == "ALL" else row.mode)


def _review_codes(row, result, *, after_close: bool) -> list[str]:
    _, codes = _paid_amount(row, result)
    if after_close:
        codes.append(PAID_AFTER_CLOSE)
    if not result.reference_matches:
        codes.append(REFERENCE_MISMATCH)
    if (result.tip_amount or 0) > 0 or (result.cashback_amount or 0) > 0:
        codes.append(TIP_OR_CASHBACK)
    if result.currency and result.currency != INR:
        codes.append(CURRENCY_NOT_INR)
    if result.message_code != TXN_DONE:
        codes.append(MESSAGE_CODE_UNEXPECTED)
    if row.mode != "ALL" and result.payment_mode and result.payment_mode != row.mode:
        codes.append(MODE_DIFFERS)
    if not _paid_mode(row, result) and not result.card_type:
        codes.append(PAYMENT_MODE_UNKNOWN)
    if not result.txn_id:
        codes.append(TXN_ID_MISSING)
    return codes


def _location(row):
    location = row.terminal.location
    if location is None or location.facility_id != row.invoice.facility_id:
        return None
    return location


def _evidence(row, result) -> None:
    """What the vendor said was paid, kept even when it cannot be recorded."""
    paid, _ = _paid_amount(row, result)
    row.txn_id = result.txn_id
    row.paid_amount = paid
    row.method = ezetap.reconciliation_method(_paid_mode(row, result), result.card_type)
    row.vendor_data = {**row.vendor_data, **result.details}
    row.vendor_message_code = result.message_code or row.vendor_message_code


def _closed_before_paid(row) -> bool:
    # a row closed by its own recording failures was not paid after a close
    return row.status in CLOSED and row.error_code != SETTLEMENT_FAILED


def _settle(row, result, now) -> bool:
    # a failed first recording of a late payment leaves the reason behind
    after_close = (
        _closed_before_paid(row) or PAID_AFTER_CLOSE in row.review_reason.splitlines()
    )
    try:
        # a savepoint: a failure undoes the recording but keeps the row lock
        with transaction.atomic():
            _record(row, result, now, after_close=after_close)
    except ObjectLocked:
        # another channel is recording on the invoice; the next answer retries
        row.refresh_from_db()
        logger.info("POS payment %s: invoice busy, recording later", row.external_id)
        return False
    except _SettlementConflictError:
        _settlement_conflict(row, result, now)
        return False
    except IntegrityError as exc:
        message = str(exc)
        if (
            "razorpay_pos_unique_paid_txn" in message
            or "reconciliation_id_key" in message
        ):
            _settlement_conflict(row, result, now)
        else:
            _settlement_failed(row, result, now, exc)
        return False
    except Exception as exc:
        _settlement_failed(row, result, now, exc)
        return False
    return True


def _record(row, result, now, *, after_close: bool) -> None:
    paid, _ = _paid_amount(row, result)
    codes = _review_codes(row, result, after_close=after_close)
    notes = [REVIEW_NOTES[code] for code in codes]
    reference = result.txn_id or row.p2p_request_id
    degraded = row.settle_failures >= SETTLE_FAILURE_LIMIT
    pos_details = {
        **{
            key: value
            for key, value in result.details.items()
            if key != ABSTRACT_STATUS
        },
        "pos_payment_id": str(row.external_id),
        "terminal_name": row.terminal.name,
    }
    recorded = record_payment(
        row.invoice,
        reference=reference,
        amount=paid,
        channel=RazorpayCapturedPayment.Channel.POS,
        note=f"Collected on Razorpay POS terminal {row.terminal.name}.",
        paid_at=result.paid_at,
        method=ezetap.reconciliation_method(_paid_mode(row, result), result.card_type),
        kind=PaymentReconciliationKindOptions.deposit.value,
        created_by=row.created_by,
        # after repeated failures, the least that can go wrong
        location=None if degraded else _location(row),
        authorization=result.auth_code,
        extensions={
            "care_razorpay__pos": {"pos_payment_id": str(row.external_id)}
            if degraded
            else pos_details
        },
        review_reasons=notes,
        transfer=False,
        schedule_rebalance=False,
    )
    if recorded is None:
        reconciliation = _recorded_before(row, reference)
        found = [ALREADY_RECORDED]
    else:
        reconciliation = recorded.reconciliation
        found = [reason for reason in recorded.review_reasons if reason not in notes]

    _evidence(row, result)
    row.paid_amount = paid
    row.reconciliation = reconciliation
    row.status = Status.PAID
    row.error_code = ""
    row.vendor_error_code = ""
    row.error_message = ""
    row.closed_at = now
    row.watch_until = None
    for reason in (*codes, *found):
        _flag(row, reason)
    row.save()


def _recorded_before(row, reference) -> PaymentReconciliation:
    """The reconciliation an earlier credit under this reference made."""
    reconciliation = (
        PaymentReconciliation.objects.filter(
            target_invoice=row.invoice, reference_number=reference
        )
        .order_by("created_date")
        .first()
    )
    if reconciliation is None:
        raise _NothingToLinkError
    if (
        RazorpayPOSPayment.objects.filter(reconciliation=reconciliation)
        .exclude(pk=row.pk)
        .exists()
    ):
        raise _SettlementConflictError
    return reconciliation


def _settlement_failed(row, result, now, exc) -> None:
    row.refresh_from_db()
    if _closed_before_paid(row):
        # the code below hides that from the next attempt
        _flag(row, PAID_AFTER_CLOSE)
    row.settle_failures += 1
    _evidence(row, result)
    row.last_status_at = now
    row.error_code = SETTLEMENT_FAILED
    if row.settle_failures >= SETTLE_FAILURE_LIMIT and row.status in ACTIVE:
        # free the terminal and the invoice; retries go on without a limit
        row.status = Status.FAILED
        row.closed_at = now
    logger.warning(
        "POS payment %s was paid but could not be recorded (attempt %s): %s",
        row.external_id,
        row.settle_failures,
        type(exc).__name__,
    )
    _flag(row, SETTLEMENT_FAILED)
    row.save()


def _settlement_conflict(row, result, now) -> None:
    row.refresh_from_db()
    _evidence(row, result)
    row.last_status_at = now
    row.error_code = SETTLEMENT_CONFLICT
    if row.status != Status.FAILED:
        row.status = Status.FAILED
        row.closed_at = now
    # nothing more to ask the vendor; a person has to look at it
    row.watch_until = None
    _flag(row, SETTLEMENT_CONFLICT)
    row.save()


# --- cancel -----------------------------------------------------------------


def cancel(pk, user) -> RazorpayPOSPayment:
    """Ask for the payment to be withdrawn from the terminal. Idempotent.

    Only a later status answer closes the row: a customer who has already paid
    is still recorded.
    """
    now = care_now()
    advance_clock(Q(pk=pk), now)
    requested = False
    with locked_pos_payment(pk) as row:
        if row.status == Status.INITIATING:
            raise POSError(
                PUSH_IN_PROGRESS,
                "The payment request is still being sent to the terminal.",
                status_code=http_status.HTTP_409_CONFLICT,
                payment=row,
            )
        if can_cancel(row):
            row.status = Status.CANCEL_REQUESTED
            row.cancel_source = CancelSource.CARE
            row.cancelled_by = user
            row.cancel_requested_at = now
            row.save()
            requested = True
    if requested and vendor_reachable():
        _send_cancel(row, now)
    return get_payment(pk)


def _cancel_due(row, now) -> bool:
    if row.error_code == SETTLEMENT_FAILED:
        # reported paid: the status call retries the recording instead
        return False
    if row.status == Status.PUSHED:
        deadline = timeout_at(row)
        return deadline is not None and deadline <= now
    return row.status == Status.CANCEL_REQUESTED and cache.get(cancel_key(row)) is None


def _cancel_on_timeout(row, now) -> str:
    if row.status == Status.PUSHED:
        try:
            with locked_pos_payment(row.pk) as locked:
                if (
                    locked.status != Status.PUSHED
                    or locked.error_code == SETTLEMENT_FAILED
                ):
                    return SKIPPED
                locked.status = Status.CANCEL_REQUESTED
                locked.cancel_source = CancelSource.TIMEOUT
                locked.error_code = TIMED_OUT
                locked.cancel_requested_at = now
                locked.save()
        except ObjectLocked:
            return SKIPPED
        row = locked
    return _send_cancel(row, now)


def _send_cancel(row, now) -> str:
    if not cache.add(cancel_key(row), 1, CANCEL_RETRY_INTERVAL):
        return SKIPPED
    creds = _credentials(row)
    if creds is None:
        return SKIPPED
    _mark_polled(row.pk, now)
    try:
        result = ezetap.cancel(
            creds, request_id=row.p2p_request_id, device_id=row.terminal.device_id
        )
    except ezetap.POSUnreachable:
        _vendor_down()
        return UNREACHABLE
    _vendor_answered()
    if result.ok or result.error == PAYMENT_IN_PROGRESS:
        cache.set(cancel_key(row), 1, IN_FLIGHT_WAIT)
    if result.state == ezetap.MISMATCH or result.error == PAYMENT_IN_PROGRESS:
        try:
            with locked_pos_payment(row.pk) as locked:
                if result.state == ezetap.MISMATCH:
                    _flag(locked, REQUEST_MISMATCH)
                elif (
                    locked.status == Status.CANCEL_REQUESTED
                    and locked.error_code != SETTLEMENT_FAILED
                ):
                    locked.error_code = PAYMENT_IN_PROGRESS
                locked.save()
        except ObjectLocked:
            pass
    return ANSWERED


# --- poller -----------------------------------------------------------------


def _not_polled_since(now, seconds: int) -> Q:
    return Q(last_polled_at__isnull=True) | Q(
        last_polled_at__lte=now - _seconds(seconds)
    )


def _due_groups(now):
    with_id = ~Q(p2p_request_id="")
    return (
        (
            Q(status__in=(Status.PUSHED, Status.CANCEL_REQUESTED, Status.UNKNOWN))
            & with_id,
            LIVE_LIMIT,
        ),
        (
            Q(status__in=CLOSED, watch_until__gt=now)
            & with_id
            & _not_polled_since(now, WATCH_INTERVAL),
            WATCHED_LIMIT,
        ),
        (
            Q(error_code=SETTLEMENT_FAILED)
            & ~Q(status__in=(Status.PAID, *ACTIVE))
            & with_id
            & _not_polled_since(now, SETTLE_RETRY_INTERVAL),
            SETTLE_RETRY_LIMIT,
        ),
    )


def poll_payments() -> None:
    """One poller tick: time-based changes, then status calls for what is due."""
    now = care_now()
    advance_clock(None, now)
    groups = _due_groups(now)
    due = Q()
    for condition, _ in groups:
        due |= condition
    if not RazorpayPOSPayment.objects.filter(due).exists():
        return
    try:
        with Lock(POLL_LOCK_KEY, POLL_LOCK_TIMEOUT):
            _poll_groups(groups)
    except ObjectLocked:
        logger.info("Previous POS poll is still running; skipping this tick")


def _poll_groups(groups) -> None:
    started = time.monotonic()
    deadlines = (started + LIVE_BUDGET, started + TICK_BUDGET, started + TICK_BUDGET)
    seen = set()
    failures = 0
    for (condition, limit), deadline in zip(groups, deadlines, strict=True):
        pks = list(
            RazorpayPOSPayment.objects.filter(condition)
            .order_by(F("last_polled_at").asc(nulls_first=True), "created_date")
            .values_list("pk", flat=True)[:limit]
        )
        polled = 0
        for pk in pks:
            if pk in seen:
                continue
            # every group gets at least one row, however the time went
            if polled and time.monotonic() >= deadline:
                break
            seen.add(pk)
            polled += 1
            outcome = _poll_one(pk)
            if outcome == UNREACHABLE:
                failures += 1
                if failures >= TRANSPORT_FAILURE_LIMIT:
                    logger.warning("POS vendor not answering; ending this poll early")
                    return
            elif outcome == ANSWERED:
                failures = 0


def _poll_one(pk) -> str:
    try:
        return _refresh(pk, CELERY)
    except Exception as exc:
        # one row that fails must not stop the rows behind it
        logger.warning("POS poll of payment %s failed: %s", pk, type(exc).__name__)
        return POLL_FAILED
