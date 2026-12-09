import logging
import time
from functools import partial

import pydantic
import requests
from django.db import transaction
from drf_spectacular.utils import extend_schema
from razorpay.errors import BadRequestError
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from care.emr.api.viewsets.base import emr_exception_handler
from care.emr.locks.billing import InvoiceLock
from care.emr.models.invoice import Invoice
from care_razorpay import abdm_compat, payments, tasks
from care_razorpay.api.collection import (
    READ_PERMISSION,
    WRITE_PERMISSION,
    authorize,
    collectible_invoice,
)
from care_razorpay.api.serializers.qr_code import (
    CreateQRCodeRequest,
    QRCode,
    QRCodeRecord,
)
from care_razorpay.locks import CREATE_NS, advisory_xact_lock
from care_razorpay.models import RazorpayQRCode
from care_razorpay.settings import plugin_settings as settings
from care_razorpay.utils.razorpay import CONNECT_TIMEOUT, razorpay_client

logger = logging.getLogger(__name__)

# The invoice's create lock is held across the gateway calls, so together they
# must end well inside the 30 seconds a worker gets for one request.
CREATE_BUDGET_SECONDS = 20
# a create started with less than this left could outlive the request
MIN_CREATE_SECONDS = 4

SLOW_GATEWAY = "Razorpay is responding slowly"
UNREADABLE_QR = "Razorpay returned a QR code CARE could not read"


class _Budget:
    """The time Razorpay may still take while the invoice's create lock is held."""

    def __init__(self, seconds: float):
        self.ends_at = time.monotonic() + seconds

    def remaining(self) -> float:
        return self.ends_at - time.monotonic()

    def timeout(self) -> tuple[float, float]:
        remaining = max(self.remaining(), 1)
        return (
            min(CONNECT_TIMEOUT, remaining),
            min(settings.RAZORPAY_REQUEST_TIMEOUT, remaining),
        )


def _serialize(qr_code: dict) -> dict | None:
    """The response body for a gateway QR code; None when it cannot be read."""
    try:
        return QRCode.model_validate(qr_code).model_dump()
    except pydantic.ValidationError:
        logger.exception("Razorpay returned a QR code that could not be read")
        return None


def _serialize_record(record: RazorpayQRCode) -> dict:
    return QRCodeRecord.from_record(record).model_dump(mode="json")


def _gateway_failure(exc: Exception) -> Response:
    if isinstance(exc, requests.exceptions.RequestException):
        return _slow_gateway()
    return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


def _slow_gateway() -> Response:
    return Response(
        {"detail": SLOW_GATEWAY}, status=status.HTTP_503_SERVICE_UNAVAILABLE
    )


def _gateway_payload(invoice, data: CreateQRCodeRequest, amount) -> dict:
    payload = {
        "type": "upi_qr",
        "name": invoice.title or f"Invoice {invoice.external_id}",
        "usage": data.usage.value,
        "fixed_amount": data.is_amount_fixed,
        "payment_amount": None if amount is None else payments.amount_paise(amount),
        "description": invoice.title or None,
        "close_by": int(data.closes_at.timestamp()) if data.closes_at else None,
        "notes": payments.invoice_notes(invoice),
    }
    # Razorpay wants a field it does not apply left out, not sent as null
    return {key: value for key, value in payload.items() if value is not None}


def _retire(records) -> None:
    """Close replaced QR codes at the gateway, once their replacement is committed."""
    for record in records:
        transaction.on_commit(partial(tasks.close_stale_qr.delay, record.pk))


def _close_unreadable(qr_code, budget: _Budget) -> None:
    """Best effort: a QR code CARE keeps no row for should not stay payable."""
    qr_id = qr_code.get("id") if isinstance(qr_code, dict) else None
    if not qr_id:
        return
    try:
        razorpay_client.qrcode.close(qr_id, timeout=budget.timeout())
    except Exception:
        logger.exception("Failed to close unreadable Razorpay QR code %s", qr_id)


def _reuse(record: RazorpayQRCode, budget: _Budget) -> Response | None:
    """Answer with the invoice's current QR code, or None to make a new one.

    A QR code with a payment CARE has not recorded yet is credited and returned
    whatever state it is in: replacing it would ask the patient to pay again.
    A closed one whose payments are all on the invoice already is replaced.

    Raises BadRequestError when Razorpay refuses to show the QR code at all.
    """
    try:
        qr_code = razorpay_client.qrcode.fetch(record.qr_id, timeout=budget.timeout())
    except BadRequestError:
        raise
    except Exception as e:
        return _gateway_failure(e)
    closed = qr_code.get("status") == RazorpayQRCode.Status.CLOSED
    received = qr_code.get("payments_count_received") or 0
    # when every payment Razorpay counts is on the invoice already, there is
    # nothing to ask it for
    recorded = not received or record.captured_payments.count() >= received
    items = []
    if not recorded:
        try:
            items = razorpay_client.qrcode.fetch_all_payments(
                record.qr_id, timeout=budget.timeout()
            )
        except Exception as e:
            return _gateway_failure(e)
    body = _serialize(qr_code)
    if body is None:
        return Response({"detail": UNREADABLE_QR}, status=status.HTTP_400_BAD_REQUEST)

    if closed or received:
        # credits what the webhook has not; the row takes the gateway's status
        payments.credit_qr_payments(record.invoice, record, qr_code, items)
    if closed and recorded:
        return None
    return Response(body, status=status.HTTP_200_OK)


class QRCodeViewSet(GenericViewSet):
    permission_classes = (IsAuthenticated,)

    def get_exception_handler(self):
        return emr_exception_handler

    def _record(self, qr_id, permission=WRITE_PERMISSION) -> RazorpayQRCode:
        record = (
            RazorpayQRCode.objects.select_related(
                "invoice__account", "invoice__facility"
            )
            .filter(qr_id=qr_id)
            .first()
        )
        if not record:
            raise NotFound("QR code not found")
        authorize(self.request.user, record.invoice.facility, permission)
        return record

    @extend_schema(
        description="List the Razorpay QR codes CARE created for an invoice, newest first.",
    )
    def list(self, request):
        invoice_id = request.query_params.get("invoice")
        if not invoice_id:
            raise ValidationError("invoice is required")
        invoice = (
            Invoice.objects.select_related("facility")
            .filter(external_id=invoice_id)
            .first()
        )
        if not invoice:
            raise NotFound("Invoice not found")
        authorize(request.user, invoice.facility, READ_PERMISSION)
        records = (
            RazorpayQRCode.objects.filter(invoice=invoice)
            .select_related("invoice")
            .order_by("-created_date")
        )
        statuses = request.query_params.get("status")
        if statuses:
            records = records.filter(status__in=statuses.split(","))
        results = [_serialize_record(record) for record in records]
        return Response({"count": len(results), "results": results})

    @extend_schema(
        description="Retrieve a Razorpay QR code created through CARE",
        responses={200: QRCode},
    )
    def retrieve(self, request, pk):
        self._record(pk, READ_PERMISSION)
        try:
            qr_code = razorpay_client.qrcode.fetch(pk)
        except Exception as e:
            return Response(
                {"detail": str(e)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            QRCode.model_validate(qr_code).model_dump(),
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description=(
            "Ask Razorpay for the QR code's payments and record any that the "
            "webhook has not delivered. `gateway_checked` tells whether Razorpay "
            "answered; `gateway` is its payload when it did."
        ),
        request=None,
        responses={200: QRCodeRecord},
    )
    @action(detail=True, methods=["POST"])
    def refresh(self, request, pk=None):
        record = self._record(pk)
        fetched = payments.fetch_gateway_qr(record)
        gateway = None
        if fetched is not None:
            payments.credit_qr_payments(record.invoice, record, *fetched)
            gateway = QRCode.model_validate(fetched[0]).model_dump()
            record.refresh_from_db()
        return Response(
            {
                "qr_code": _serialize_record(record),
                "gateway": gateway,
                "gateway_checked": fetched is not None,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        description=(
            "Create a Razorpay QR code for an issued invoice's outstanding "
            "balance. Returns the invoice's live QR code (200) when it already "
            "has one for the same usage and amount. A QR code with a payment "
            "that had not been recorded yet is credited and returned (200) "
            "instead of being replaced."
        ),
        request=CreateQRCodeRequest,
        responses={200: QRCode, 201: QRCode},
    )
    def create(self, request):
        data = CreateQRCodeRequest.model_validate(request.data)
        invoice = collectible_invoice(request.user, data.invoice_id)
        blocked = abdm_compat.scan_pay_blocked_message(invoice)
        if blocked:
            raise ValidationError(blocked)

        if not hasattr(invoice.facility, "razorpayaccount"):
            return Response(
                {"detail": "Razorpay account not found for facility"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with InvoiceLock(invoice), transaction.atomic():
            # The cache lock goes when this block exits, which is before an atomic
            # request commits; this one keeps a second creator out until then.
            advisory_xact_lock(CREATE_NS, invoice.pk)
            budget = _Budget(CREATE_BUDGET_SECONDS)
            outstanding = payments.invoice_outstanding(invoice)
            if outstanding <= 0:
                raise ValidationError("Invoice has no outstanding balance")
            amount = outstanding if data.is_amount_fixed else None

            active = list(
                RazorpayQRCode.objects.filter(
                    invoice=invoice, status=RazorpayQRCode.Status.ACTIVE
                )
                .select_related("invoice__account", "invoice__facility")
                .order_by("-created_date")
            )
            existing = next(
                (
                    record
                    for record in active
                    if record.usage == data.usage.value and record.amount == amount
                ),
                None,
            )
            if existing:
                try:
                    response = _reuse(existing, budget)
                except BadRequestError:
                    # Refused, not unanswered: these keys cannot see the QR code,
                    # as with a row left by other keys. Holding out for it would
                    # refuse every later request too, so it is replaced, and
                    # retired with the rest in case it can still be paid.
                    logger.warning(
                        "Razorpay refused to show QR code %s; replacing it",
                        existing.qr_id,
                        exc_info=True,
                    )
                else:
                    active.remove(existing)
                    if response is not None:
                        if status.is_success(response.status_code):
                            _retire(active)
                        return response

            if budget.remaining() < MIN_CREATE_SECONDS:
                return _slow_gateway()
            try:
                qr_code = razorpay_client.qrcode.create(
                    _gateway_payload(invoice, data, amount), timeout=budget.timeout()
                )
            except Exception as e:
                return _gateway_failure(e)

            # before the row exists, so a QR code nobody was shown leaves none
            body = _serialize(qr_code)
            if body is not None:
                payments.create_qr_record(invoice, qr_code, data.usage.value)
                _retire(active)
                return Response(body, status=status.HTTP_201_CREATED)

        _close_unreadable(qr_code, budget)
        return Response({"detail": UNREADABLE_QR}, status=status.HTTP_400_BAD_REQUEST)
