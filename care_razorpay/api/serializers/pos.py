"""Request and response bodies of the Razorpay POS API.

The app key is write-only: it is accepted by POSConfigRequest and appears in no
response model.
"""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import (
    UUID4,
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
)

from care.emr.resources.payment_reconciliation.spec import (
    PaymentReconciliationOutcomeOptions,
    PaymentReconciliationStatusOptions,
)
from care_razorpay import pos
from care_razorpay.utils import ezetap

SERIAL_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
# the vendor fields a paid payment shows, besides its transaction id
TXN_KEYS = tuple(
    key for key in ezetap.DETAIL_KEYS if key not in ("txn_id", "abstract_status")
)
# rows whose vendor evidence is shown although nothing (or not this) was recorded
TXN_EVIDENCE_CODES = (pos.SETTLEMENT_FAILED, pos.SETTLEMENT_CONFLICT)


class _Request(BaseModel):
    # an unknown key is refused rather than ignored, so a typo is not silently lost
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class POSConfigRequest(_Request):
    username: str = Field(min_length=1, max_length=64)
    # omitted or blank keeps the stored key; required when there is none
    api_key: str | None = Field(default=None, max_length=255)
    org_code: str = Field(default="", max_length=25)


class POSTerminalCreateRequest(_Request):
    facility: UUID4
    name: str = Field(min_length=1, max_length=100)
    terminal_type: Literal["android", "soundbox"]
    serial_number: str = Field(pattern=SERIAL_PATTERN)
    account_label: str = Field(default="", max_length=64)
    location: UUID4 | None = None
    is_active: bool = True


class POSTerminalUpdateRequest(_Request):
    """Only the keys sent are changed; serial number and type are fixed."""

    name: str = Field(default="", min_length=1, max_length=100)
    account_label: str = Field(default="", max_length=64)
    location: UUID4 | None = None
    is_active: bool = True


class POSPaymentCreateRequest(_Request):
    invoice: UUID4
    terminal: UUID4
    # checked by the service, which answers amount_invalid for anything unusable
    amount: StrictStr | StrictInt | StrictFloat | None = None
    mode: str | None = Field(default=None, min_length=1, max_length=16)


class POSConfigPermissions(BaseModel):
    can_collect: bool
    can_manage_terminals: bool
    can_manage_credentials: bool


class POSConfigOverride(BaseModel):
    username: str
    org_code: str
    has_api_key: bool
    modified_date: datetime


class POSConfig(BaseModel):
    facility: UUID4
    configured: bool
    credential_source: Literal["facility", "deployment"] | None
    deployment_configured: bool
    active_terminal_count: int
    payment_timeout_seconds: int
    permissions: POSConfigPermissions
    override: POSConfigOverride | None = None


class POSLocation(BaseModel):
    id: UUID4
    name: str
    parent_name: str | None = None


class POSTerminal(BaseModel):
    id: UUID4
    name: str
    terminal_type: str
    serial_last4: str
    location: POSLocation | None = None
    is_active: bool
    busy: bool
    modes: list[str]
    # managers only
    serial_number: str = ""
    account_label: str = ""

    @classmethod
    def render(cls, terminal, *, busy: bool, manager: bool) -> dict:
        location = terminal.location
        data = cls(
            id=terminal.external_id,
            name=terminal.name,
            terminal_type=terminal.terminal_type,
            serial_last4=terminal.serial_last4,
            location=None
            if location is None
            else POSLocation(
                id=location.external_id,
                name=location.name,
                parent_name=location.parent.name if location.parent_id else None,
            ),
            is_active=terminal.is_active,
            busy=busy,
            modes=list(terminal.modes),
            serial_number=terminal.serial_number,
            account_label=terminal.account_label,
        )
        exclude = None if manager else {"serial_number", "account_label"}
        return data.model_dump(mode="json", exclude=exclude)


class POSTerminalRef(BaseModel):
    id: UUID4
    name: str
    terminal_type: str


class POSUser(BaseModel):
    id: UUID4
    name: str


class POSTxn(BaseModel):
    txn_id: str
    rrn: str | None = None
    auth_code: str | None = None
    payment_mode: str | None = None
    card_brand: str | None = None
    card_type: str | None = None
    card_last4: str | None = None
    tid: str | None = None
    mid: str | None = None
    paid_at: str | None = None


class POSPayment(BaseModel):
    id: UUID4
    invoice_id: UUID4
    invoice_number: str
    terminal: POSTerminalRef
    amount: Decimal
    mode: str
    status: str
    vendor_stage: Literal["queued", "sent", "received", "done"] | None = None
    error_code: str
    error_message: str
    paid_amount: Decimal | None = None
    method: str
    reconciliation_id: UUID4 | None = None
    txn: POSTxn | None = None
    needs_review: bool
    review_reason: str
    cancel_source: Literal["care", "timeout", "terminal"] | None = None
    can_cancel: bool
    vendor_reachable: bool
    created_by: POSUser | None = None
    created_date: datetime
    pushed_at: datetime | None = None
    timeout_at: datetime | None = None
    server_time: datetime

    @classmethod
    def render(cls, row, *, now: datetime, vendor_reachable: bool) -> dict:
        terminal = row.terminal
        user = row.created_by
        return cls(
            id=row.external_id,
            invoice_id=row.invoice.external_id,
            invoice_number=row.invoice.number or "",
            terminal=POSTerminalRef(
                id=terminal.external_id,
                name=terminal.name,
                terminal_type=terminal.terminal_type,
            ),
            amount=row.amount,
            mode=row.mode,
            status=row.status,
            vendor_stage=ezetap.vendor_stage(row.vendor_message_code),
            error_code=row.error_code,
            error_message=row.error_message,
            paid_amount=row.paid_amount,
            method=row.method,
            reconciliation_id=_reconciliation_id(row),
            txn=_txn(row),
            needs_review=row.needs_review,
            review_reason=row.review_reason,
            cancel_source=row.cancel_source or None,
            can_cancel=pos.can_cancel(row),
            vendor_reachable=vendor_reachable,
            created_by=None
            if user is None
            else POSUser(id=user.external_id, name=user.full_name or user.username),
            created_date=row.created_date,
            pushed_at=row.pushed_at,
            timeout_at=pos.timeout_at(row),
            server_time=now,
        ).model_dump(mode="json")


class POSPaymentList(BaseModel):
    count: int
    results: list[dict]
    # what a new payment asks for by default: the outstanding, floored to cents
    outstanding: Decimal
    active_payment_id: UUID4 | None = None
    blocked_code: Literal["abdm_order_open", "unrecorded_payment"] | None = None


def _reconciliation_id(row):
    # only a payment record that still counts towards the invoice is offered
    reconciliation = row.reconciliation
    if (
        reconciliation is None
        or reconciliation.status != PaymentReconciliationStatusOptions.active.value
        or reconciliation.outcome != PaymentReconciliationOutcomeOptions.complete.value
    ):
        return None
    return reconciliation.external_id


def _txn(row) -> POSTxn | None:
    if row.status != pos.Status.PAID and row.error_code not in TXN_EVIDENCE_CODES:
        return None
    details = row.vendor_data or {}
    return POSTxn(
        txn_id=row.txn_id or str(details.get("txn_id") or ""),
        **{key: str(details[key]) if details.get(key) else None for key in TXN_KEYS},
    )
