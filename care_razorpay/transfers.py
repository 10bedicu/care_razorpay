"""Route transfers of captured QR payments to the facility's linked account.

A payment link carries its transfer in the order Razorpay creates for it. A QR
code has no order, so its money stays in the main account until the captured
payment is transferred from here.
"""

import logging
from datetime import timedelta

import requests
from django.db import transaction
from razorpay.errors import BadRequestError, GatewayError, ServerError

from care.utils.lock import Lock, ObjectLocked
from care.utils.time_util import care_now
from care_razorpay import payments
from care_razorpay.locks import lock_row
from care_razorpay.models import (
    RazorpayAccount,
    RazorpayCapturedPayment,
    RazorpayQRCode,
)
from care_razorpay.settings import plugin_settings as settings
from care_razorpay.utils.razorpay import razorpay_client

logger = logging.getLogger(__name__)

TransferStatus = RazorpayCapturedPayment.TransferStatus

# what a later try may still change; created and skipped are final
UNFINISHED = (TransferStatus.PENDING, TransferStatus.FAILED)
LOCK_SECONDS = 120
MIN_TRANSFER_PAISE = 100
# a transfer in one of these states never reaches the linked account
DEAD_TRANSFER_STATUSES = {"failed", "reversed"}
# Razorpay's refusal when earlier transfers already used up the payment
ALREADY_TRANSFERRED = "greater than the captured amount"
# Razorpay not answering, as against Razorpay refusing one transfer
OUTAGE_ERRORS = (requests.exceptions.RequestException, GatewayError, ServerError)
# a sweep that keeps meeting an outage is stopped, so that it cannot hold the worker
SWEEP_OUTAGE_LIMIT = 2

NO_ACCOUNT = "Route transfer skipped: the facility has no enabled Razorpay account"
TOO_SMALL = "Route transfer skipped: the amount is under 1 rupee"
TOO_OLD = "Route transfer skipped: the payment was captured too long ago"
GAVE_UP = "Route transfer to the facility's Razorpay account failed"


def _transfers(result) -> list[dict]:
    items = result.get("items") if isinstance(result, dict) else result
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and item.get("id")]


def _existing_transfer(payment_id: str, account_id: str) -> dict | None:
    """A transfer of this payment to the account that is still good, if any."""
    for transfer in _transfers(razorpay_client.payment.transfers(payment_id)):
        if (
            transfer.get("recipient") == account_id
            and transfer.get("status") not in DEAD_TRANSFER_STATUSES
        ):
            return transfer
    return None


def _create_transfer(captured: RazorpayCapturedPayment, account_id: str) -> dict:
    """Transfer the whole payment, as the order of a payment link does."""
    payload = {
        "transfers": [
            {
                "account": account_id,
                "amount": payments.amount_paise(captured.amount),
                "currency": "INR",
                "notes": payments.invoice_notes(captured.invoice),
                "linked_account_notes": ["invoice_id"],
                "on_hold": False,
            }
        ]
    }
    try:
        result = razorpay_client.payment.transfer(captured.reference, payload)
    except BadRequestError as exc:
        if ALREADY_TRANSFERRED not in str(exc).lower():
            raise
        # an earlier try went through and its answer was lost
        transfer = _existing_transfer(captured.reference, account_id)
        if transfer is None:
            raise
        return transfer
    transfer = next(iter(_transfers(result)), None)
    if transfer is None:
        raise payments.RazorpayError("Razorpay did not return a transfer")
    if transfer.get("status") in DEAD_TRANSFER_STATUSES:
        msg = f"Razorpay transfer {transfer['id']} is {transfer['status']}"
        raise payments.RazorpayError(msg)
    return transfer


def _too_old(captured: RazorpayCapturedPayment) -> bool:
    reconciliation = captured.reconciliation
    paid_at = reconciliation.payment_datetime if reconciliation else None
    max_age = timedelta(seconds=settings.RAZORPAY_QR_TRANSFER_MAX_AGE)
    return (paid_at or captured.created_date) < care_now() - max_age


def _flag(row, reason: str) -> None:
    if reason not in row.review_reason.splitlines():
        row.flag_for_review(reason)


def _save(captured: RazorpayCapturedPayment, status: str, review: str = "") -> None:
    """Write the outcome of one try; a review reason also goes on the QR code.

    Raises ObjectLocked, and writes nothing, while the QR code is being
    settled; the retry sweep comes back to the payment.
    """
    captured.transfer_status = status
    with transaction.atomic():
        if review:
            _flag(captured, review)
            if captured.qr_code_id:
                record = lock_row(RazorpayQRCode.objects, captured.qr_code_id)
                _flag(record, review)
                record.save(
                    update_fields=["needs_review", "review_reason", "modified_date"]
                )
        captured.save(
            update_fields=[
                "transfer_status",
                "transfer_id",
                "transfer_error",
                "transfer_attempts",
                "needs_review",
                "review_reason",
                "modified_date",
            ]
        )


def _skip(captured: RazorpayCapturedPayment, reason: str) -> str:
    _save(captured, TransferStatus.SKIPPED, review=reason)
    logger.error(
        "Razorpay payment %s on invoice %s: %s",
        captured.reference,
        captured.invoice.external_id,
        reason,
    )
    return captured.transfer_status


def _record_failure(captured: RazorpayCapturedPayment, exc: Exception) -> str:
    captured.transfer_error = f"{type(exc).__name__}: {exc}"
    captured.transfer_attempts += 1
    gave_up = captured.transfer_attempts >= settings.RAZORPAY_QR_TRANSFER_MAX_ATTEMPTS
    _save(captured, TransferStatus.FAILED, review=GAVE_UP if gave_up else "")
    logger.log(
        logging.ERROR if gave_up else logging.WARNING,
        "Razorpay transfer of payment %s failed (attempt %s): %s",
        captured.reference,
        captured.transfer_attempts,
        captured.transfer_error,
    )
    return captured.transfer_status


def _transfer(captured: RazorpayCapturedPayment) -> tuple[str, Exception | None]:
    """One try at the transfer: the status it left the payment in, and what failed."""
    account = RazorpayAccount.objects.filter(
        facility=captured.invoice.facility, is_enabled=True
    ).first()
    if account is None:
        return _skip(captured, NO_ACCOUNT), None
    if payments.amount_paise(captured.amount) < MIN_TRANSFER_PAISE:
        return _skip(captured, TOO_SMALL), None

    try:
        transfer = _existing_transfer(captured.reference, account.account_id)
        if transfer is None and not _too_old(captured):
            transfer = _create_transfer(captured, account.account_id)
    except Exception as exc:
        return _record_failure(captured, exc), exc
    if transfer is None:
        # A transfer made earlier is taken up whatever the payment's age, but a
        # replay or a late check must not move money that settled long ago.
        return _skip(captured, TOO_OLD), None
    captured.transfer_id = transfer["id"]
    captured.transfer_error = ""
    _save(captured, TransferStatus.CREATED)
    return captured.transfer_status, None


def _attempt(captured_pk: int) -> tuple[str | None, Exception | None]:
    """ensure_transfer, with the error a failed try ended in."""
    if not settings.RAZORPAY_QR_TRANSFER_ENABLED:
        return None, None
    with Lock(f"razorpay:qr_transfer:{captured_pk}", LOCK_SECONDS):
        captured = (
            RazorpayCapturedPayment.objects.select_related(
                "invoice__facility",
                "invoice__account",
                "invoice__patient",
                "reconciliation",
            )
            .filter(pk=captured_pk)
            .first()
        )
        if (
            not captured
            or captured.transfer_id
            or captured.transfer_status not in UNFINISHED
        ):
            return None, None
        return _transfer(captured)


def ensure_transfer(captured_pk: int) -> str | None:
    """Send one captured QR payment on to the facility's linked account, once.

    Returns the transfer status it left the payment in, or None when there was
    nothing to do. Runs after the settlement has committed and never inside it:
    a transfer that fails must not undo the record of money received. Raises
    ObjectLocked when another worker is on the same payment.
    """
    return _attempt(captured_pk)[0]


def retry_transfers(limit: int = 100) -> None:
    """Try the transfers that have not gone through again, oldest first.

    Only Razorpay not answering stops the sweep. A transfer it refuses, such as
    one to a facility whose account id is wrong, fails by itself and does not
    hold up the transfers behind it.
    """
    unfinished = (
        RazorpayCapturedPayment.objects.filter(
            transfer_status__in=UNFINISHED,
            transfer_attempts__lt=settings.RAZORPAY_QR_TRANSFER_MAX_ATTEMPTS,
        )
        .order_by("created_date")
        .values_list("pk", flat=True)[:limit]
    )
    outages = 0
    for pk in list(unfinished):
        try:
            _status, error = _attempt(pk)
        except ObjectLocked:
            logger.info("Razorpay transfer %s is being handled elsewhere", pk)
            continue
        except Exception:
            # its failure could not even be saved, so it will be tried again
            logger.exception("Razorpay transfer %s could not be retried", pk)
            continue
        outages = outages + 1 if isinstance(error, OUTAGE_ERRORS) else 0
        if outages >= SWEEP_OUTAGE_LIMIT:
            logger.warning(
                "Razorpay is not answering; leaving the remaining transfers for now"
            )
            return
