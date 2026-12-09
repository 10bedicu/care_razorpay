from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models, transaction
from django.db.models import Q
from django.db.models.functions import Lower

from care.utils.models.base import BaseModel


class RazorpayPOSConfig(BaseModel):
    """A facility's own POS Bridge credentials, used instead of the deployment's.

    The audit log prints the changed values of every save() made in a request
    and a deleted instance whole, so an existing row is only changed with
    QuerySet.update() and removed with ``remove_for_facility`` (key blanked
    first). Rows are deleted for good: a soft-deleted one would still hold the
    one-to-one slot and the key.
    """

    facility = models.OneToOneField(
        "facility.Facility",
        on_delete=models.PROTECT,
        related_name="razorpay_pos_config",
    )
    username = models.CharField(max_length=64)
    # never serialised; the name keeps it under Sentry's default scrubbing
    api_key = models.CharField(max_length=255)
    org_code = models.CharField(max_length=25, blank=True, default="")
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    def delete(self, *args, **kwargs):
        type(self)._base_manager.filter(pk=self.pk).update(api_key="")  # noqa: SLF001
        self.api_key = ""
        return models.Model.delete(self, *args, **kwargs)

    @classmethod
    def remove_for_facility(cls, facility_id: int, *, leftovers_only=False) -> int:
        """Delete the facility's override, soft-deleted leftovers included.

        With ``leftovers_only`` just those, which would still hold the slot.
        """
        rows = cls._base_manager.filter(facility_id=facility_id)
        if leftovers_only:
            rows = rows.filter(deleted=True)
        with transaction.atomic():
            rows.update(api_key="")
            deleted, _ = rows.delete()
        return deleted


class RazorpayPOSTerminal(BaseModel):
    """A POS Bridge device a facility collects payments on."""

    class Type(models.TextChoices):
        ANDROID = "android"
        SOUNDBOX = "soundbox"

    # the vendor addresses a device as "<serial>|<suffix>"
    DEVICE_SUFFIXES = {
        Type.ANDROID: "ezetap_android",
        Type.SOUNDBOX: "razorpay_pos_soundbox",
    }
    # the first mode is the default: the customer chooses on the terminal
    MODES = {
        Type.ANDROID: ("ALL", "CARD", "UPI", "BHARATQR"),
        Type.SOUNDBOX: ("UPI",),
    }

    facility = models.ForeignKey(
        "facility.Facility", on_delete=models.PROTECT, related_name="+"
    )
    name = models.CharField(max_length=100)
    # stored and sent as typed; fixed after create, like terminal_type
    serial_number = models.CharField(
        max_length=64, validators=[RegexValidator(r"^[A-Za-z0-9_-]{1,64}$")]
    )
    terminal_type = models.CharField(max_length=16, choices=Type.choices)
    # selects the settlement account (TID) at the vendor; superusers only
    account_label = models.CharField(max_length=64, blank=True, default="")
    location = models.ForeignKey(
        "emr.FacilityLocation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        constraints = [
            # deployment-wide: one vendor device can belong to one facility only
            models.UniqueConstraint(
                Lower("serial_number"),
                "terminal_type",
                condition=Q(deleted=False),
                name="razorpay_pos_terminal_unique_serial",
            ),
        ]

    @property
    def device_id(self) -> str:
        return f"{self.serial_number}|{self.DEVICE_SUFFIXES[self.terminal_type]}"

    @property
    def modes(self) -> tuple[str, ...]:
        return self.MODES[self.terminal_type]

    @property
    def default_mode(self) -> str:
        return self.modes[0]

    @property
    def serial_last4(self) -> str:
        return self.serial_number[-4:]


class POSPaymentStatus(models.TextChoices):
    INITIATING = "initiating"
    PUSHED = "pushed"
    CANCEL_REQUESTED = "cancel_requested"
    UNKNOWN = "unknown"
    PAID = "paid"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


# a row in one of these holds its terminal and its invoice
POS_ACTIVE_STATUSES = (
    POSPaymentStatus.INITIATING,
    POSPaymentStatus.PUSHED,
    POSPaymentStatus.CANCEL_REQUESTED,
    POSPaymentStatus.UNKNOWN,
)
POS_CLOSED_STATUSES = (
    POSPaymentStatus.FAILED,
    POSPaymentStatus.CANCELLED,
    POSPaymentStatus.EXPIRED,
)


class RazorpayPOSPayment(BaseModel):
    """One amount pushed to a POS terminal for an invoice, and what became of it.

    ``reference`` (sent as externalRefNumber) is this row's external id, so a
    vendor answer can always be tied back to the row that asked for it.
    """

    Status = POSPaymentStatus
    ACTIVE = POS_ACTIVE_STATUSES
    CLOSED = POS_CLOSED_STATUSES

    class CancelSource(models.TextChoices):
        CARE = "care"
        TIMEOUT = "timeout"
        TERMINAL = "terminal"

    invoice = models.ForeignKey("emr.Invoice", on_delete=models.PROTECT)
    terminal = models.ForeignKey(
        RazorpayPOSTerminal, on_delete=models.PROTECT, related_name="payments"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    mode = models.CharField(max_length=16)
    status = models.CharField(
        max_length=20,
        choices=POSPaymentStatus.choices,
        default=POSPaymentStatus.INITIATING,
        db_index=True,
    )
    p2p_request_id = models.CharField(max_length=64, blank=True, default="")
    vendor_message_code = models.CharField(max_length=64, blank=True, default="")
    error_code = models.CharField(max_length=48, blank=True, default="")
    vendor_error_code = models.CharField(max_length=48, blank=True, default="")
    error_message = models.CharField(max_length=256, blank=True, default="")
    pushed_at = models.DateTimeField(null=True, blank=True)
    # the vendor's last answer about the row
    last_status_at = models.DateTimeField(null=True, blank=True)
    # the last attempt to ask, answered or not
    last_polled_at = models.DateTimeField(null=True, blank=True)
    cancel_requested_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    cancel_source = models.CharField(
        max_length=8, choices=CancelSource.choices, blank=True, default=""
    )
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # a closed row is still asked about until then, for a late AUTHORIZED
    watch_until = models.DateTimeField(null=True, blank=True, db_index=True)
    txn_id = models.CharField(max_length=64, blank=True, default="")
    paid_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    method = models.CharField(max_length=8, blank=True, default="")
    reconciliation = models.OneToOneField(
        "emr.PaymentReconciliation",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="razorpay_pos_payment",
    )
    # whitelisted vendor fields only (utils.ezetap.DETAIL_KEYS)
    vendor_data = models.JSONField(default=dict, blank=True)
    settle_failures = models.PositiveSmallIntegerField(default=0)
    needs_review = models.BooleanField(default=False, db_index=True)
    review_reason = models.TextField(blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["terminal"],
                condition=Q(status__in=POS_ACTIVE_STATUSES, deleted=False),
                name="razorpay_pos_one_active_per_terminal",
            ),
            models.UniqueConstraint(
                fields=["invoice"],
                condition=Q(status__in=POS_ACTIVE_STATUSES, deleted=False),
                name="razorpay_pos_one_active_per_invoice",
            ),
            models.UniqueConstraint(
                fields=["p2p_request_id"],
                condition=~Q(p2p_request_id=""),
                name="razorpay_pos_unique_request",
            ),
            models.UniqueConstraint(
                fields=["txn_id"],
                condition=Q(status=POSPaymentStatus.PAID) & ~Q(txn_id=""),
                name="razorpay_pos_unique_paid_txn",
            ),
            models.CheckConstraint(
                condition=Q(amount__gt=0), name="razorpay_pos_amount_positive"
            ),
            models.CheckConstraint(
                condition=~Q(status=POSPaymentStatus.PAID)
                | Q(reconciliation__isnull=False),
                name="razorpay_pos_paid_has_reconciliation",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "last_polled_at"], name="razorpay_pos_status_polled"
            ),
            models.Index(
                fields=["invoice", "-created_date"], name="razorpay_pos_invoice_recent"
            ),
        ]

    @property
    def reference(self) -> str:
        return self.external_id.hex

    @property
    def is_active(self) -> bool:
        return self.status in POS_ACTIVE_STATUSES

    def flag_for_review(self, reason: str) -> bool:
        """Add a review reason once; True when it was not there before."""
        self.needs_review = True
        reasons = self.review_reason.splitlines()
        if reason in reasons:
            return False
        self.review_reason = "\n".join([*reasons, reason]).strip()
        return True
