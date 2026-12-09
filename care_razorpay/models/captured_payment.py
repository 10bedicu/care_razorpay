from django.db import models
from django.db.models import Q

from care.utils.models.base import BaseModel


class RazorpayCapturedPayment(BaseModel):
    """One gateway payment credited to an invoice, whichever channel collected it.

    The unique constraint is what stops the same payment being credited twice
    when two writers race past every other check.
    """

    class Channel(models.TextChoices):
        PAYMENT_LINK = "payment_link"
        QR_CODE = "qr_code"
        POS = "pos"

    class TransferStatus(models.TextChoices):
        NOT_REQUIRED = "not_required"
        PENDING = "pending"
        CREATED = "created"
        FAILED = "failed"
        SKIPPED = "skipped"

    invoice = models.ForeignKey("emr.Invoice", on_delete=models.PROTECT)
    # the gateway's id for the payment; the link id when it reported none
    reference = models.CharField(max_length=255)
    channel = models.CharField(max_length=16, choices=Channel.choices)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    reconciliation = models.OneToOneField(
        "emr.PaymentReconciliation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    payment = models.ForeignKey(
        "care_razorpay.RazorpayPayment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="captured_payments",
    )
    qr_code = models.ForeignKey(
        "care_razorpay.RazorpayQRCode",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="captured_payments",
    )
    # Route transfer of the captured amount to the facility's linked account
    transfer_status = models.CharField(
        max_length=16,
        choices=TransferStatus.choices,
        default=TransferStatus.NOT_REQUIRED,
        db_index=True,
    )
    transfer_id = models.CharField(max_length=255, blank=True, default="")
    transfer_error = models.TextField(blank=True, default="")
    transfer_attempts = models.PositiveSmallIntegerField(default=0)
    needs_review = models.BooleanField(default=False, db_index=True)
    review_reason = models.TextField(blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["invoice", "reference"],
                condition=Q(deleted=False),
                name="razorpay_captured_unique_reference",
            ),
        ]

    def flag_for_review(self, reason: str) -> None:
        self.needs_review = True
        self.review_reason = f"{self.review_reason}\n{reason}".strip()
