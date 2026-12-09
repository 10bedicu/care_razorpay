import logging
from datetime import timedelta

from abdm.models.payment_order import (
    PAYMENT_ORDER_PAID_STATUSES,
    PaymentOrder,
    PaymentOrderStatus,
)
from abdm.service.v3.payment_providers import (
    PaymentProvider,
    close_payment_order,
    create_payment_reconciliation,
    register_provider,
    remember_transaction_reference,
)
from abdm.settings import plugin_settings as abdm_settings
from django.db import transaction

from care.utils.time_util import care_now
from care_razorpay import payments
from care_razorpay.locks import lock_row
from care_razorpay.models import RazorpayCapturedPayment
from care_razorpay.reconciliation import record_payment

logger = logging.getLogger(__name__)

# Webhook events that settle a scan-and-pay order. A partial payment is not
# one of them; that still falls through to the invoice-notes path.
SCAN_PAY_LINK_EVENTS = {
    "payment_link.paid": "paid",
    "payment_link.cancelled": "cancelled",
    "payment_link.expired": "expired",
}

ORDER_ALREADY_CLOSED = "scan-and-pay order was already closed by another payment"


def _scan_pay_order(link_id: str):
    return (
        PaymentOrder.objects.filter(payment_link_id=link_id)
        .select_related(
            "invoice__account", "invoice__facility", "health_facility__facility"
        )
        .first()
    )


def _record_second_payment(order, reference: str, amount) -> None:
    """Record a paid scan-and-pay link whose order another payment already closed.

    ABDM records nothing once an order is paid. That is right when the order's
    own payment is what closed it (a replayed event, or staff marked it paid by
    hand), and wrong when a link, QR code or terminal payment recorded by this
    plug closed it first: the patient then paid twice, and this is new money.
    """
    order.refresh_from_db(fields=["transaction_id"])
    invoice = order.invoice
    if not RazorpayCapturedPayment.objects.filter(
        invoice=invoice, reference=order.transaction_id
    ).exists():
        return
    # the link id is what a poll records under when it cannot list the payments
    if payments.already_reconciled(invoice, [reference, order.payment_link_id]):
        return
    if amount is None:
        logger.error(
            "Razorpay payment %s on scan-and-pay order %s came without an amount "
            "after the order was closed; not recorded",
            reference,
            order.order_number,
        )
        return
    with transaction.atomic():
        record_payment(
            invoice,
            reference=reference,
            amount=amount,
            channel=RazorpayCapturedPayment.Channel.PAYMENT_LINK,
            note=payments.PAYMENT_LINK_NOTE,
            review_reasons=(ORDER_ALREADY_CLOSED,),
            aliases=(order.payment_link_id,),
        )


def apply_scan_pay_status(order, status: str, *, reference: str, amount=None) -> None:
    """Apply a Razorpay link status to a scan-and-pay order.

    Paid records a reconciliation, and that signal notifies the PHR; a payment
    on an order that another payment already closed is recorded for review.
    Cancelled and expired close the order, which notifies too. Any other status
    leaves the order payable.

    Raises ObjectLocked while another writer is on the order. The webhook is
    then stored and replayed; ABDM's poll and its status check come back later.
    """
    status = (status or "").lower()
    with transaction.atomic():
        # ABDM re-reads the order without locking it, under a cache lock that is
        # gone before an atomic request commits. Holding the row until then is
        # what makes the next writer see what this one did to the order.
        lock_row(PaymentOrder.objects, order.pk)
        if status == "paid":
            if not create_payment_reconciliation(order, reference, amount=amount):
                _record_second_payment(order, reference, amount)
        elif status == "cancelled":
            close_payment_order(order, PaymentOrderStatus.CANCELED, reference=reference)
        elif status == "expired":
            close_payment_order(order, PaymentOrderStatus.EXPIRED, reference=reference)
        else:
            remember_transaction_reference(order, reference)
            logger.info(
                "Razorpay order %s not paid, status %s", order.order_number, status
            )


def reconcile_abdm_event(payment_link: dict, payment: dict | None, event: str) -> bool:
    """Reconcile an ABDM scan-and-pay order from a Razorpay webhook.

    Returns True when the link matches a scan-and-pay order. Partial payments
    are left for the invoice-notes fallback, which records the actual amount
    instead of the full invoice total.
    """
    status = SCAN_PAY_LINK_EVENTS.get(event)
    if status is None:
        return False

    link_id = payment_link.get("id")
    if not link_id:
        return False

    order = _scan_pay_order(link_id)
    if not order or not order.invoice_id:
        return False

    reference = (payment or {}).get("id") or link_id
    amount = (payment or {}).get("amount")
    apply_scan_pay_status(
        order,
        status,
        reference=reference,
        amount=payments.paise_to_rupees(amount) if amount is not None else None,
    )
    return True


@register_provider
class RazorpayProvider(PaymentProvider):
    name = "razorpay"

    def create_payment_link(self, invoice) -> dict:
        # Not stored on RazorpayPayment. ABDM tracks the link on PaymentOrder,
        # and the webhook reconciles it through reconcile_abdm_event.
        # The link should stop being payable when ABDM gives up on the order
        # (Razorpay rejects expiries under 15 minutes).
        max_age = max(
            abdm_settings.ABDM_SCAN_AND_PAY_ORDER_MAX_AGE, payments.MIN_EXPIRY_SECONDS
        )
        link = payments.create_gateway_link(
            invoice, expires_at=care_now() + timedelta(seconds=max_age)
        )
        return {
            "order_number": invoice.number or str(invoice.external_id),
            "payment_link_id": link["id"],
            "payment_url": link["short_url"],
            "amount": invoice.total_gross,
        }

    def reconcile_order(self, order) -> bool:
        if (
            not order.invoice_id
            or not order.payment_link_id
            or order.status in PAYMENT_ORDER_PAID_STATUSES
        ):
            return False
        link = payments.razorpay_client.payment_link.fetch(order.payment_link_id)
        status = (link.get("status") or "").lower()
        expires_at = payments.link_expires_at(link)
        if (
            status not in ("paid", "cancelled")
            and expires_at
            and expires_at <= care_now()
        ):
            status = "expired"
        reference = payments.payment_reference(link, order.payment_link_id)
        amount_paid = link.get("amount_paid")
        apply_scan_pay_status(
            order,
            status,
            reference=reference,
            amount=payments.paise_to_rupees(amount_paid) if amount_paid else None,
        )
        return True
