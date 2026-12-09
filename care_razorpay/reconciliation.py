import logging
from dataclasses import dataclass
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q, Sum

from care.emr.models.payment_reconciliation import PaymentReconciliation
from care.emr.resources.account.sync_items import rebalance_account_task
from care.emr.resources.invoice.spec import InvoiceStatusOptions
from care.emr.resources.payment_reconciliation.spec import (
    PaymentReconciliationIssuerTypeOptions,
    PaymentReconciliationKindOptions,
    PaymentReconciliationOutcomeOptions,
    PaymentReconciliationPaymentMethodOptions,
    PaymentReconciliationStatusOptions,
    PaymentReconciliationTypeOptions,
)
from care.utils.rounding.rounding import care_round
from care.utils.time_util import care_now
from care_razorpay import abdm_compat
from care_razorpay.locks import SETTLE_NS, advisory_xact_lock
from care_razorpay.models import RazorpayCapturedPayment
from care_razorpay.settings import plugin_settings as settings

logger = logging.getLogger(__name__)

# 100 ms apart: long enough for another channel's settlement to commit, short
# enough to fail (and be replayed) well inside a request
SETTLE_LOCK_ATTEMPTS = 20


@dataclass(frozen=True)
class Recorded:
    reconciliation: PaymentReconciliation
    captured: RazorpayCapturedPayment
    # the caller's reasons followed by the ones found here
    review_reasons: tuple[str, ...]


def invoice_outstanding(invoice) -> Decimal:
    """Invoice total less settled payments, plus credit notes (as the account does)."""
    totals = PaymentReconciliation.objects.filter(
        target_invoice=invoice,
        status=PaymentReconciliationStatusOptions.active.value,
        outcome=PaymentReconciliationOutcomeOptions.complete.value,
    ).aggregate(
        paid=Sum("amount", filter=Q(is_credit_note=False)),
        credited=Sum("amount", filter=Q(is_credit_note=True)),
    )
    paid = totals["paid"] or Decimal(0)
    credited = totals["credited"] or Decimal(0)
    return care_round(Decimal(invoice.total_gross) - paid + credited)


def _found_reasons(invoice, amount: Decimal) -> list[str]:
    reasons = []
    outstanding = invoice_outstanding(invoice)
    if amount > outstanding:
        reasons.append(
            f"amount {amount:.2f} exceeds the outstanding balance of {outstanding:.2f}"
        )
    if invoice.status != InvoiceStatusOptions.issued.value:
        reasons.append(f"invoice is {invoice.status}, not issued")
    if abdm_compat.scan_pay_order_open(invoice):
        reasons.append("a scan-and-pay order is open for the invoice")
    return reasons


def record_payment(
    invoice,
    *,
    reference: str,
    amount: Decimal,
    channel: str,
    note: str,
    paid_at=None,
    method: str = PaymentReconciliationPaymentMethodOptions.debc.value,
    kind: str = PaymentReconciliationKindOptions.online.value,
    created_by=None,
    location=None,
    authorization: str = "",
    extensions: dict | None = None,
    review_reasons=(),
    payment=None,
    qr_code=None,
    transfer: bool = False,
    aliases=(),
    schedule_rebalance: bool = True,
) -> Recorded | None:
    """Credit one gateway payment to an invoice, exactly once.

    Returns None when the payment was credited before, under ``reference`` or
    one of ``aliases`` (other ids the same money may have been recorded under).
    Money that moved is always recorded; anything odd about it is returned as
    review reasons and written into the note.

    Must run inside the transaction in which the caller locked its own row. The
    per-invoice lock taken here is held until that transaction ends, so writers
    for other channels see this payment when they compute the outstanding
    balance; it raises ObjectLocked if another writer keeps it too long.
    """
    if not reference:
        msg = "A payment cannot be recorded without a reference"
        raise ValueError(msg)
    advisory_xact_lock(SETTLE_NS, invoice.pk, attempts=SETTLE_LOCK_ATTEMPTS)

    references = [reference, *(alias for alias in aliases if alias)]
    # any status: a cancelled reconciliation must not be credited again
    if PaymentReconciliation.objects.filter(
        target_invoice=invoice, reference_number__in=references
    ).exists():
        return None
    try:
        with transaction.atomic():
            captured = RazorpayCapturedPayment.objects.create(
                invoice=invoice,
                reference=reference,
                channel=channel,
                amount=amount,
                payment=payment,
                qr_code=qr_code,
            )
    except IntegrityError:
        return None

    # before the reconciliation exists: saving it can close the scan-and-pay order
    reasons = list(dict.fromkeys([*review_reasons, *_found_reasons(invoice, amount)]))
    if reasons:
        note = f"{note} Needs review: {'; '.join(reasons)}"
    with abdm_compat.allow_scan_pay_mutation():
        reconciliation = PaymentReconciliation.objects.create(
            target_invoice=invoice,
            facility=invoice.facility,
            account=invoice.account,
            reconciliation_type=PaymentReconciliationTypeOptions.payment.value,
            status=PaymentReconciliationStatusOptions.active.value,
            kind=kind,
            issuer_type=PaymentReconciliationIssuerTypeOptions.patient.value,
            outcome=PaymentReconciliationOutcomeOptions.complete.value,
            method=method,
            payment_datetime=paid_at or care_now(),
            amount=amount,
            tendered_amount=amount,
            returned_amount=0,
            is_credit_note=False,
            authorization=authorization,
            disposition="",
            note=note,
            reference_number=reference,
            created_by=created_by,
            updated_by=created_by,
            location=location,
            extensions=extensions or {},
        )

    captured.reconciliation = reconciliation
    for reason in reasons:
        captured.flag_for_review(reason)
    if transfer and settings.RAZORPAY_QR_TRANSFER_ENABLED:
        captured.transfer_status = RazorpayCapturedPayment.TransferStatus.PENDING
    captured.save(
        update_fields=[
            "reconciliation",
            "needs_review",
            "review_reason",
            "transfer_status",
            "modified_date",
        ]
    )
    if reasons:
        logger.error(
            "Razorpay %s payment %s on invoice %s needs review: %s",
            channel,
            reference,
            invoice.external_id,
            "; ".join(reasons),
        )
    if schedule_rebalance:
        account_id = invoice.account_id
        transaction.on_commit(lambda: rebalance_account_task.delay(account_id))
    return Recorded(reconciliation, captured, tuple(reasons))
