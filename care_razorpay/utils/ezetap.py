"""POS Bridge (Ezetap ``p2padapter``) client: push an amount to a terminal, ask
about it, cancel it.

The app key travels in every request body. No variable here may hold that
body, and no exception raised from inside ``requests`` may leave this module:
Sentry records frame locals and scrubs only the top-level key names it knows.
"""

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import wraps
from http import HTTPStatus

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from care.emr.resources.payment_reconciliation.spec import (
    PaymentReconciliationPaymentMethodOptions as Method,
)
from care_razorpay.pos_credentials import POSCredentials
from care_razorpay.settings import plugin_settings as settings

logger = logging.getLogger(__name__)

PAY_PATH = "/api/3.0/p2padapter/pay"
STATUS_PATH = "/api/3.0/p2padapter/status"
CONNECT_TIMEOUT = 3
# the vendor's limit for externalRefNumber and its siblings
REFERENCE_MAX_LENGTH = 56
# first one that parses to more than zero is the amount paid
AMOUNT_FIELDS = ("amount", "amountOriginal")
CENT = Decimal("0.01")

# POSResult.state
PENDING = "pending"
PAID = "paid"
FAILED = "failed"
REVERSED = "reversed"
CANCELLED = "cancelled"
EXPIRED = "expired"
NOT_FOUND = "not_found"
MISMATCH = "mismatch"
ERROR = "error"

# POSResult.error, beyond the rejection codes below
PUSH_UNCONFIRMED = "push_unconfirmed"
VENDOR_REJECTED = "vendor_rejected"
PAYMENT_DECLINED = "payment_declined"
PAYMENT_IN_PROGRESS = "payment_in_progress"

# a push refused with one of these provably put nothing on the terminal
REJECTION_CODES = {
    "EZETAP_0000073": "credentials_rejected",
    "EZETAP_0000079": "credentials_rejected",
    "EZETAP_0000382": "terminal_not_registered",
    "EZETAP_0000148": "terminal_not_registered",
    "EZETAP_6000001": "mode_not_enabled",
    "EZETAP_0000039": "amount_rejected",
    "EZETAP_0000050": "amount_rejected",
    "EZETAP_0000162": "amount_rejected",
    "EZETAP_0000385": "terminal_offline",
    "EZETAP_0000381": "terminal_offline",
    "EZETAP_0000384": "terminal_offline",
    # another notification is pending on the device; nothing was queued
    "EZETAP_0000623": "terminal_busy_at_vendor",
}
# server errors and "similar payment already made": the push may have landed
UNCONFIRMED_PUSH_CODES = frozenset(
    {"EZETAP_0000033", "EZETAP_0000000", "EZETAP_0000001", "EZETAP_0000149"}
)
NOT_FOUND_CODE = "EZETAP_0000383"
# duplicate cancel; already skipped on the device
CANCEL_ACCEPTED_CODES = frozenset({"EZETAP_0000607", "EZETAP_0000609"})
CANCEL_NOT_FOUND_CODES = frozenset({"EZETAP_0000604", NOT_FOUND_CODE})
# the symbolic realCode the sandbox sent with each numeric errorCode
REAL_CODES = {
    "AUTH_FAILED": "EZETAP_0000073",
    "P2P_DEVICE_NOT_FOUND": "EZETAP_0000382",
    "PAYMENT_MODE_NOT_FOUND": "EZETAP_6000001",
    "P2P_DEVICE_BUSY_WITH_PENDING_NOTIFICATION": "EZETAP_0000623",
    "P2P_NOTIFICATION_NOT_FOUND": NOT_FOUND_CODE,
    "P2P_DUPLICATE_CANCEL_REQUEST": "EZETAP_0000607",
    "P2P_ORIGINAL_REQUEST_NOT_FOUND_FOR_CANCEL": "EZETAP_0000604",
}
PAYMENT_INITIATED = "P2P_PAYMENT_INITIATED"

PAID_STATUS = "AUTHORIZED"
REVERSED_STATUSES = frozenset(
    {
        "VOIDED",
        "VOID_PENDING",
        "REVERSED",
        "REVERSAL_PENDING",
        "REFUNDED",
        "AUTHORIZED_REFUNDED",
    }
)
EXPIRED_CODE = "P2P_STATUS_IN_EXPIRED"
CANCELLED_CODES = frozenset(
    {"P2P_DEVICE_CANCELED", "P2P_STATUS_IN_CANCELED_FROM_EXTERNAL_SYSTEM"}
)
VENDOR_STAGES = {
    "P2P_STATUS_QUEUED": "queued",
    "P2P_DEVICE_SENT": "sent",
    "P2P_DEVICE_RECEIVED": "received",
    "P2P_DEVICE_TXN_DONE": "done",
}

# the only vendor fields ever stored or returned (RazorpayPOSPayment.vendor_data)
DETAIL_KEYS = (
    "txn_id",
    "rrn",
    "auth_code",
    "payment_mode",
    "card_brand",
    "card_type",
    "card_last4",
    "tid",
    "mid",
    "paid_at",
    "abstract_status",
)
BLANK_VALUES = frozenset({"N/A", "NA", "NULL", "NONE"})
VENDOR_CODE = re.compile(r"EZETAP_\d+")
# the vendor refuses references with "unsupported characters" (EZETAP_0000037)
UNSAFE_REFERENCE_CHARACTERS = re.compile(r"[^A-Za-z0-9 _-]")


class POSUnreachable(Exception):  # noqa: N818
    """No usable answer from the vendor.

    ``sent`` is False only when the request provably never reached it.
    """

    def __init__(self, operation: str, *, sent: bool, reason: str):
        super().__init__(f"POS {operation}: {reason}")
        self.operation = operation
        self.sent = sent
        self.reason = reason


@dataclass(frozen=True)
class POSResult:
    state: str
    ok: bool
    # ours: a REJECTION_CODES value or one of the codes above
    error: str = ""
    vendor_code: str = ""
    real_code: str = ""
    message: str = ""
    message_code: str = ""
    # the transaction's "status"; absent while the notification is pending
    txn_status: str = ""
    # as echoed by the vendor (returned by it, for a push)
    request_id: str = ""
    reference: str = ""
    reference_matches: bool = True
    txn_id: str = ""
    amount: Decimal | None = None
    tip_amount: Decimal | None = None
    cashback_amount: Decimal | None = None
    currency: str = ""
    payment_mode: str = ""
    card_type: str = ""
    auth_code: str = ""
    paid_at: datetime | None = None
    # DETAIL_KEYS only, JSON-safe
    details: dict = field(default_factory=dict)

    @property
    def vendor_stage(self) -> str | None:
        return vendor_stage(self.message_code)


def vendor_stage(message_code: str) -> str | None:
    return VENDOR_STAGES.get((message_code or "").upper())


def reconciliation_method(payment_mode: str, card_type: str = "") -> str:
    """The core payment method for what the customer actually paid with."""
    mode = (payment_mode or "").upper()
    if mode == "CARD" or (not mode and card_type):
        if (card_type or "").upper() == "CREDIT":
            return Method.ccca.value
        return Method.debc.value
    return {
        "UPI": Method.ddpo.value,
        "BHARATQR": Method.ddpo.value,
        "CASH": Method.cash.value,
        "CHEQUE": Method.chck.value,
    }.get(mode, Method.debc.value)


def amount_text(amount: Decimal) -> str:
    """Rupees with two decimals; refuses anything that would need rounding."""
    value = Decimal(str(amount))
    if not value.is_finite() or value <= 0 or value != value.quantize(CENT):
        msg = "A POS amount must be positive with at most two decimals"
        raise ValueError(msg)
    return f"{value.quantize(CENT)}"


def push(
    creds: POSCredentials,
    *,
    device_id: str,
    amount: Decimal,
    reference: str,
    invoice_number: str,
    mode: str,
    account_label: str = "",
) -> POSResult:
    """Send an amount to a terminal.

    ok=True with ``request_id`` when the vendor queued it. Otherwise ``error``
    is a REJECTION_CODES value or VENDOR_REJECTED (nothing reached the
    terminal) or PUSH_UNCONFIRMED (it may have). POSUnreachable(sent=False)
    means nothing was sent; sent=True is as uncertain as PUSH_UNCONFIRMED.
    """
    value = amount_text(amount)
    if not reference or len(reference) > REFERENCE_MAX_LENGTH:
        msg = f"A POS reference must be 1 to {REFERENCE_MAX_LENGTH} characters"
        raise ValueError(msg)
    return _push(
        creds,
        device_id,
        value,
        reference,
        # informational only: nothing is matched on it
        UNSAFE_REFERENCE_CHARACTERS.sub("-", invoice_number or "")[
            :REFERENCE_MAX_LENGTH
        ],
        mode,
        account_label,
    )


def _guarded(operation: str):
    """Turn anything unexpected into POSUnreachable(sent=True).

    It is raised outside the ``except`` block, so it carries no reference to
    the original exception or its frames.
    """

    def decorate(func):
        @wraps(func)
        def call(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except POSUnreachable:
                raise
            except Exception as exc:
                failure = type(exc).__name__
            logger.warning("POS %s failed: %s", operation, failure)
            raise POSUnreachable(operation, sent=True, reason=failure)

        return call

    return decorate


@_guarded("pay")
def _push(creds, device_id, value, reference, invoice_number, mode, account_label):
    data, http_status, elapsed = _post(
        "pay",
        reference,
        lambda: requests.post(
            _url(PAY_PATH),
            json={
                "username": creds.username,
                "appKey": creds.api_key,
                **_org_code(creds),
                "amount": value,
                "externalRefNumber": reference,
                **({"externalRefNumber2": invoice_number} if invoice_number else {}),
                "pushTo": {"deviceId": device_id},
                "mode": mode,
                **({"accountLabel": account_label} if account_label else {}),
            },
            timeout=(CONNECT_TIMEOUT, settings.RAZORPAY_POS_REQUEST_TIMEOUT),
            allow_redirects=False,
        ),
    )
    result = _push_result(data)
    _log_answer("pay", reference, http_status, elapsed, result)
    return result


@_guarded("status")
def status(
    creds: POSCredentials,
    *,
    request_id: str,
    expected_reference: str,
    read_timeout: float | None = None,
) -> POSResult:
    """What the vendor says about a pushed request; see _status_result."""
    data, http_status, elapsed = _post(
        "status",
        expected_reference,
        lambda: requests.post(
            _url(STATUS_PATH),
            json={
                "username": creds.username,
                "appKey": creds.api_key,
                "origP2pRequestId": request_id,
            },
            timeout=(
                CONNECT_TIMEOUT,
                read_timeout or settings.RAZORPAY_POS_REQUEST_TIMEOUT,
            ),
            allow_redirects=False,
        ),
    )
    result = _status_result(data, request_id, expected_reference)
    _log_answer("status", expected_reference, http_status, elapsed, result)
    return result


@_guarded("cancel")
def cancel(creds: POSCredentials, *, request_id: str, device_id: str) -> POSResult:
    """Ask the vendor to withdraw a pushed request.

    Only a later status answer says whether it was withdrawn: ok=True means the
    vendor took the request (or already had it), error=PAYMENT_IN_PROGRESS that
    the customer is paying, state=NOT_FOUND that it knows no such request.
    """
    data, http_status, elapsed = _post(
        "cancel",
        request_id,
        lambda: requests.post(
            _url(settings.RAZORPAY_POS_CANCEL_PATH),
            json={
                "username": creds.username,
                "appKey": creds.api_key,
                "origP2pRequestId": request_id,
                "pushTo": {"deviceId": device_id},
            },
            timeout=(CONNECT_TIMEOUT, settings.RAZORPAY_POS_REQUEST_TIMEOUT),
            allow_redirects=False,
        ),
    )
    result = _cancel_result(data, request_id)
    _log_answer("cancel", request_id, http_status, elapsed, result)
    return result


def _url(path: str) -> str:
    return f"{settings.RAZORPAY_POS_BASE_URL.rstrip('/')}/{path.lstrip('/')}"


def _org_code(creds) -> dict:
    # the vendor kit lists orgCode for pay only; status and cancel went without
    # it in the sandbox
    return {"orgCode": creds.org_code} if creds.org_code else {}


def _never_sent(exc: Exception) -> bool:
    # raised before a connection is attempted, or while making one
    if isinstance(
        exc,
        requests.ConnectTimeout
        | requests.exceptions.InvalidURL
        | requests.exceptions.MissingSchema
        | requests.exceptions.InvalidSchema,
    ):
        return True
    # requests raises this same class for "reset after sending"; only a failed
    # connect (refused, DNS) proves the request never left
    if isinstance(exc, requests.ConnectionError) and exc.args:
        cause = exc.args[0]
        return isinstance(cause, MaxRetryError) and isinstance(
            cause.reason, NewConnectionError
        )
    return False


def _post(operation: str, reference: str, send) -> tuple[dict, int, int]:
    started = time.monotonic()
    failure = None
    try:
        response = send()
    except Exception as exc:
        failure, sent = type(exc).__name__, not _never_sent(exc)
    elapsed = _elapsed(started)
    if failure:
        logger.warning(
            "POS %s %s failed after %d ms: %s (sent=%s)",
            operation,
            reference,
            elapsed,
            failure,
            sent,
        )
        # outside the except block: no link back to the frames that held the body
        raise POSUnreachable(operation, sent=sent, reason=failure)
    http_status = response.status_code
    reason = ""
    data = None
    if HTTPStatus.MULTIPLE_CHOICES <= http_status < HTTPStatus.BAD_REQUEST:
        # allow_redirects is off: whatever answered did not process the request
        logger.warning(
            "POS %s %s redirected: HTTP %s", operation, reference, http_status
        )
        raise POSUnreachable(operation, sent=False, reason=f"HTTP {http_status}")
    if not HTTPStatus.OK <= http_status < HTTPStatus.INTERNAL_SERVER_ERROR:
        reason = f"HTTP {http_status}"
    else:
        try:
            data = response.json(parse_float=Decimal)
        except ValueError:
            reason = f"HTTP {http_status}, not JSON"
        else:
            # a 4xx counts as an answer only when it says the call failed
            if not isinstance(data, dict) or (
                http_status >= HTTPStatus.BAD_REQUEST and data.get("success") is True
            ):
                reason = f"HTTP {http_status}, unexpected body"
    if reason:
        logger.warning(
            "POS %s %s gave no usable answer after %d ms: %s",
            operation,
            reference,
            elapsed,
            reason,
        )
        raise POSUnreachable(operation, sent=True, reason=reason)
    return data, http_status, elapsed


def _elapsed(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _log_answer(operation, reference, http_status, elapsed, result: POSResult):
    level = logging.INFO
    if result.state in (ERROR, MISMATCH, NOT_FOUND) or (
        operation != "status" and not result.ok
    ):
        level = logging.WARNING
    elif operation == "status" and result.state == PENDING:
        level = logging.DEBUG
    logger.log(
        level,
        "POS %s %s: HTTP %s in %d ms, state=%s error=%s vendor_code=%s "
        "message_code=%s txn_status=%s abstract_status=%s",
        operation,
        reference,
        http_status,
        elapsed,
        result.state,
        result.error,
        result.vendor_code,
        result.message_code,
        result.txn_status,
        result.details.get("abstract_status", ""),
    )


def _text(value, limit: int = 64) -> str:
    if value is None or isinstance(value, bool | dict | list):
        return ""
    return str(value).strip()[:limit]


def _clean(value, limit: int = 64) -> str:
    text = _text(value, limit)
    return "" if text.upper() in BLANK_VALUES else text


def _decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return number.quantize(CENT, rounding=ROUND_HALF_UP)


def _timestamp(value) -> datetime | None:
    text = _text(value)
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    # chargeSlipDate carries the terminal's offset; anything without one is unusable
    return moment if moment.tzinfo is not None else None


def _vendor_code(data: dict) -> str:
    code = _text(data.get("errorCode"), 48).upper()
    if code:
        return code
    return REAL_CODES.get(_text(data.get("realCode")).upper(), "")


def _rejection(code: str) -> str:
    return REJECTION_CODES.get(code, VENDOR_REJECTED)


def _answer_fields(data: dict) -> dict:
    return {
        "vendor_code": _vendor_code(data),
        "real_code": _text(data.get("realCode")).upper(),
        "message": _text(data.get("errorMessage") or data.get("message"), 256),
        "message_code": _text(data.get("messageCode")).upper(),
        "request_id": _text(data.get("p2pRequestId")),
    }


def _push_result(data: dict) -> POSResult:
    fields = _answer_fields(data)
    code = fields["vendor_code"]
    if data.get("success") is True and fields["request_id"]:
        return POSResult(state=PENDING, ok=True, **fields)
    if (
        data.get("success") is True
        or fields["request_id"]
        or code in UNCONFIRMED_PUSH_CODES
        or not VENDOR_CODE.fullmatch(code)
    ):
        # accepted without an id, an id with a refusal, a server error, or an
        # error that is not one of the vendor's codes: it may be on the terminal
        return POSResult(state=ERROR, ok=False, error=PUSH_UNCONFIRMED, **fields)
    return POSResult(state=FAILED, ok=False, error=_rejection(code), **fields)


def _status_result(data: dict, request_id: str, expected_reference: str) -> POSResult:
    """First match wins. Paid only on AUTHORIZED; failure is never inferred."""
    fields = _answer_fields(data)
    code = fields["vendor_code"]
    codes = {fields["message_code"], fields["real_code"]}
    txn_status = _text(data.get("status")).upper()
    echoed_reference = _text(data.get("externalRefNumber"), REFERENCE_MAX_LENGTH)
    if code == NOT_FOUND_CODE:
        state = NOT_FOUND
    elif fields["request_id"] and fields["request_id"] != request_id:
        state = MISMATCH
    elif txn_status == PAID_STATUS:
        state = PAID
    elif txn_status in REVERSED_STATUSES:
        state = REVERSED
    elif txn_status == "FAILED":
        state = FAILED
    elif txn_status.endswith("PENDING"):
        # the customer may still complete it (UPI, Bharat QR), whatever the
        # notification says
        state = PENDING
    elif txn_status == "EXPIRED" or EXPIRED_CODE in codes:
        state = EXPIRED
    elif codes & CANCELLED_CODES:
        state = CANCELLED
    elif data.get("success") is not True:
        state = ERROR
    else:
        state = PENDING
    error = ""
    if state in (FAILED, REVERSED):
        error = PAYMENT_DECLINED
    elif state == ERROR:
        error = _rejection(code)
    return POSResult(
        state=state,
        ok=data.get("success") is True,
        error=error,
        txn_status=txn_status,
        reference=echoed_reference,
        reference_matches=not echoed_reference
        or echoed_reference.lower() == expected_reference.lower(),
        **fields,
        **_transaction(data),
    )


def _cancel_result(data: dict, request_id: str) -> POSResult:
    fields = _answer_fields(data)
    code = fields["vendor_code"]
    if PAYMENT_INITIATED in {code, fields["real_code"], fields["message_code"]}:
        return POSResult(state=ERROR, ok=False, error=PAYMENT_IN_PROGRESS, **fields)
    if fields["request_id"] and fields["request_id"] != request_id:
        return POSResult(state=MISMATCH, ok=False, **fields)
    if data.get("success") is True or code in CANCEL_ACCEPTED_CODES:
        return POSResult(state=PENDING, ok=True, **fields)
    if code in CANCEL_NOT_FOUND_CODES:
        return POSResult(state=NOT_FOUND, ok=False, **fields)
    return POSResult(state=ERROR, ok=False, error=_rejection(code), **fields)


def _transaction(data: dict) -> dict:
    """The transaction fields of a status answer, whitelisted."""
    requested_mode = _text(data.get("mode")).upper()
    payment_mode = _text(data.get("paymentMode")).upper() or (
        # a specific requested mode can only be paid that way
        requested_mode if requested_mode != "ALL" else ""
    )
    card_type = _text(data.get("paymentCardType")).upper()
    auth_code = _clean(data.get("authCode"))
    paid_at = _timestamp(data.get("chargeSlipDate"))
    txn_id = _text(data.get("txnId"))
    details = {
        "txn_id": txn_id,
        "rrn": _clean(data.get("rrNumber")),
        "auth_code": auth_code,
        "payment_mode": payment_mode,
        "card_brand": _text(
            data.get("paymentCardBrand") or data.get("cardType")
        ).upper(),
        "card_type": card_type,
        "card_last4": re.sub(r"\D", "", _text(data.get("cardLastFourDigit")))[-4:],
        "tid": _clean(data.get("tid")),
        "mid": _clean(data.get("mid")),
        "paid_at": paid_at.isoformat() if paid_at else "",
        "abstract_status": _text(data.get("abstractPaymentStatus")).upper(),
    }
    return {
        "txn_id": txn_id,
        "amount": next(
            (
                value
                for value in map(_decimal, (data.get(key) for key in AMOUNT_FIELDS))
                if value is not None and value > 0
            ),
            None,
        ),
        "tip_amount": _decimal(
            data.get("amountAdditional", data.get("additionalAmount"))
        ),
        "cashback_amount": _decimal(data.get("amountCashBack")),
        "currency": _text(data.get("currencyCode")).upper(),
        "payment_mode": payment_mode,
        "card_type": card_type,
        "auth_code": auth_code,
        "paid_at": paid_at,
        "details": {key: details[key] for key in DETAIL_KEYS if details[key]},
    }
