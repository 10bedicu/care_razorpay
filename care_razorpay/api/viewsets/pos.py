"""Razorpay POS API: a facility's credentials, its terminals and its payments.

A refusal is rendered as ``{code, detail, field?, payment?}`` (``payment`` is
always a full payment record). A body pydantic refuses is rendered as
``{errors: [{type, loc, msg}]}`` without the input it was given, because these
bodies can carry the app key.
"""

import uuid
from decimal import Decimal

import pydantic
from django.db import IntegrityError, transaction
from django.db.models import BooleanField, Exists, ExpressionWrapper, OuterRef, Q
from django.utils.decorators import method_decorator
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from care.emr.api.viewsets.base import emr_exception_handler
from care.emr.models.invoice import Invoice
from care.emr.models.location import FacilityLocation
from care.facility.models import Facility
from care.security.authorization.base import AuthorizationController
from care.utils.lock import ObjectLocked
from care.utils.time_util import care_now
from care_razorpay import pos
from care_razorpay.api.collection import READ_PERMISSION, WRITE_PERMISSION, authorize
from care_razorpay.api.serializers.pos import (
    POSConfig,
    POSConfigOverride,
    POSConfigPermissions,
    POSConfigRequest,
    POSPayment,
    POSPaymentCreateRequest,
    POSPaymentList,
    POSTerminal,
    POSTerminalCreateRequest,
    POSTerminalUpdateRequest,
)
from care_razorpay.models import (
    RazorpayPOSConfig,
    RazorpayPOSPayment,
    RazorpayPOSTerminal,
)
from care_razorpay.pos_credentials import deployment_configured, pos_credentials
from care_razorpay.settings import plugin_settings as settings

# terminals are managed by those who may change the facility itself
MANAGE_PERMISSION = "can_update_facility_obj"

# refusals of the API itself; the service's are in care_razorpay.pos
INVALID_REQUEST = "invalid_request"
INVOICE_NOT_FOUND = "invoice_not_found"
API_KEY_REQUIRED = "api_key_required"
POS_PAYMENTS_IN_FLIGHT = "pos_payments_in_flight"
TERMINAL_SERIAL_EXISTS = "terminal_serial_exists"
LOCATION_NOT_FOUND = "location_not_found"
LOCATION_FACILITY_MISMATCH = "location_facility_mismatch"
ACCOUNT_LABEL_FORBIDDEN = "account_label_forbidden"

DEFAULT_LIST_LIMIT = 5
MAX_LIST_LIMIT = 50
ZERO = Decimal("0.00")


def render_payment(row, *, now=None, vendor_reachable=None) -> dict:
    return POSPayment.render(
        row,
        now=now or care_now(),
        vendor_reachable=pos.vendor_reachable()
        if vendor_reachable is None
        else vendor_reachable,
    )


def pos_exception_handler(exc, context):
    if isinstance(exc, pydantic.ValidationError):
        # core renders exc.json(), which echoes the request body: the key with it
        errors = exc.errors(
            include_url=False, include_context=False, include_input=False
        )
        return Response({"errors": errors}, status=status.HTTP_400_BAD_REQUEST)
    if isinstance(exc, pos.POSError):
        return Response(exc.body(render_payment), status=exc.status_code)
    return emr_exception_handler(exc, context)


def _external_id(value) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _query_id(request, name: str) -> uuid.UUID:
    value = request.query_params.get(name)
    key = _external_id(value) if value else None
    if key is None:
        raise pos.POSError(
            INVALID_REQUEST, f"{name} must be the id of a {name}.", field=name
        )
    return key


def _facility(key) -> Facility:
    facility = Facility.objects.filter(external_id=key).first() if key else None
    if facility is None:
        raise NotFound("Facility not found")
    return facility


def _allowed(user, permission: str, facility) -> bool:
    return bool(AuthorizationController.call(permission, user, facility))


def can_manage_terminals(user, facility) -> bool:
    return user.is_superuser or _allowed(user, MANAGE_PERMISSION, facility)


def can_see_payments(user, facility) -> bool:
    # create, refresh and cancel answer with the payment, so whoever may
    # collect sees payments as well as whoever may read them
    return _allowed(user, READ_PERMISSION, facility) or _allowed(
        user, WRITE_PERMISSION, facility
    )


def _in_use(blocker, *, visible: bool) -> pos.POSError:
    number = blocker.invoice.number if visible else ""
    return pos.POSError(
        pos.TERMINAL_BUSY,
        f"This terminal is in use for invoice {number}."
        if number
        else "This terminal is in use.",
        status_code=status.HTTP_409_CONFLICT,
        field="terminal",
        payment=blocker if visible else None,
    )


class _POSViewSet(GenericViewSet):
    permission_classes = (IsAuthenticated,)
    # DRF's OPTIONS description needs a serializer_class and a queryset
    metadata_class = None

    def get_exception_handler(self):
        return pos_exception_handler


class POSConfigViewSet(_POSViewSet):
    """Whether POS can be used in a facility, and its own credentials.

    The credentials are changed only with QuerySet.update() and removed with
    the key blanked first: the audit log prints what a save() changes and a
    deleted row whole.
    """

    lookup_field = "facility_id"

    def _superuser_facility(self, facility_id) -> Facility:
        if not self.request.user.is_superuser:
            raise PermissionDenied("Only a superuser can change POS credentials")
        return _facility(_external_id(facility_id))

    def _config(self, facility) -> dict:
        user = self.request.user
        creds = pos_credentials(facility)
        override = None
        if user.is_superuser:
            override = (
                RazorpayPOSConfig.objects.filter(facility=facility)
                .annotate(
                    has_api_key=ExpressionWrapper(
                        ~Q(api_key=""), output_field=BooleanField()
                    )
                )
                .values("username", "org_code", "has_api_key", "modified_date")
                .first()
            )
        return POSConfig(
            facility=facility.external_id,
            configured=creds is not None,
            credential_source=creds.source if creds else None,
            deployment_configured=deployment_configured(),
            active_terminal_count=RazorpayPOSTerminal.objects.filter(
                facility=facility, is_active=True
            ).count(),
            payment_timeout_seconds=settings.RAZORPAY_POS_PAYMENT_TIMEOUT,
            permissions=POSConfigPermissions(
                can_collect=_allowed(user, WRITE_PERMISSION, facility),
                can_manage_terminals=can_manage_terminals(user, facility),
                can_manage_credentials=user.is_superuser,
            ),
            override=POSConfigOverride(**override) if override else None,
        ).model_dump(mode="json")

    def _refuse_in_flight(self, facility) -> None:
        if pos.has_active_payments(facility.pk):
            raise pos.POSError(
                POS_PAYMENTS_IN_FLIGHT,
                "A POS payment in this facility is still in progress. Change the "
                "credentials once it has finished.",
                status_code=status.HTTP_409_CONFLICT,
            )

    @extend_schema(
        description=(
            "Whether Razorpay POS can be used in the facility, where its "
            "credentials come from and what the user may do with it."
        ),
        responses={200: POSConfig},
    )
    def retrieve(self, request, facility_id=None):
        facility = _facility(_external_id(facility_id))
        user = request.user
        if not (
            _allowed(user, READ_PERMISSION, facility)
            or _allowed(user, WRITE_PERMISSION, facility)
            or can_manage_terminals(user, facility)
        ):
            raise PermissionDenied("Cannot see the POS setup of this facility")
        return Response(self._config(facility))

    @extend_schema(
        description=(
            "Set the facility's own POS credentials (superusers). Leave `api_key` "
            "out to keep the stored one; it is required the first time."
        ),
        request=POSConfigRequest,
        responses={200: POSConfig},
    )
    def update(self, request, facility_id=None):
        facility = self._superuser_facility(facility_id)
        data = POSConfigRequest.model_validate(request.data)
        self._refuse_in_flight(facility)
        api_key = data.api_key or ""
        with transaction.atomic():
            # a soft-deleted row would still hold the facility's one-to-one slot
            RazorpayPOSConfig.remove_for_facility(facility.pk, leftovers_only=True)
            current = list(
                RazorpayPOSConfig.objects.select_for_update()
                .filter(facility=facility)
                .values_list("pk", flat=True)
            )
            if current:
                changes = {
                    "username": data.username,
                    "org_code": data.org_code,
                    "updated_by": request.user,
                    "modified_date": care_now(),
                }
                if api_key:
                    changes["api_key"] = api_key
                RazorpayPOSConfig.objects.filter(pk__in=current).update(**changes)
            elif not api_key:
                raise pos.POSError(
                    API_KEY_REQUIRED, "Enter the app key.", field="api_key"
                )
            else:
                try:
                    with transaction.atomic():
                        RazorpayPOSConfig.objects.create(
                            facility=facility,
                            username=data.username,
                            api_key=api_key,
                            org_code=data.org_code,
                            updated_by=request.user,
                        )
                except IntegrityError:
                    # another superuser saved credentials for it at the same moment
                    raise ObjectLocked from None
        return Response(self._config(facility))

    @extend_schema(
        description="Remove the facility's own POS credentials (superusers).",
        responses={204: None},
    )
    def destroy(self, request, facility_id=None):
        facility = self._superuser_facility(facility_id)
        self._refuse_in_flight(facility)
        RazorpayPOSConfig.remove_for_facility(facility.pk)
        return Response(status=status.HTTP_204_NO_CONTENT)


class POSTerminalViewSet(_POSViewSet):
    """A facility's POS terminals. Serial number and type are fixed once created."""

    def _require_manager(self, facility) -> None:
        if not can_manage_terminals(self.request.user, facility):
            raise PermissionDenied("Cannot manage the POS terminals of this facility")

    def _terminal(self, pk) -> RazorpayPOSTerminal:
        key = _external_id(pk)
        terminal = (
            RazorpayPOSTerminal.objects.select_related("facility", "location__parent")
            .filter(external_id=key)
            .first()
            if key
            else None
        )
        if terminal is None:
            raise NotFound("Terminal not found")
        self._require_manager(terminal.facility)
        return terminal

    def _check_account_label(self, value: str, stored: str) -> None:
        # it selects the account the vendor settles the money to
        if value != stored and not self.request.user.is_superuser:
            raise pos.POSError(
                ACCOUNT_LABEL_FORBIDDEN,
                "Only a superuser can set the account label.",
                status_code=status.HTTP_403_FORBIDDEN,
                field="account_label",
            )

    def _location(self, key, facility) -> FacilityLocation:
        location = (
            FacilityLocation.objects.select_related("parent")
            .filter(external_id=key)
            .first()
        )
        if location is None:
            raise pos.POSError(
                LOCATION_NOT_FOUND, "Location not found.", field="location"
            )
        if location.facility_id != facility.pk:
            raise pos.POSError(
                LOCATION_FACILITY_MISMATCH,
                "The location belongs to another facility.",
                field="location",
            )
        return location

    def _serial_exists(self) -> pos.POSError:
        return pos.POSError(
            TERMINAL_SERIAL_EXISTS,
            "A terminal with this serial number is already registered.",
            field="serial_number",
        )

    @extend_schema(
        description=(
            "The facility's POS terminals: active ones for users who collect "
            "payments, all of them with serial number and account label for "
            "those who manage terminals."
        ),
    )
    def list(self, request):
        facility = _facility(_query_id(request, "facility"))
        user = request.user
        manager = can_manage_terminals(user, facility)
        if not manager and not _allowed(user, WRITE_PERMISSION, facility):
            raise PermissionDenied("Cannot see the POS terminals of this facility")
        # frees terminals whose hold has run out, so `busy` is current
        pos.advance_clock(Q(terminal__facility_id=facility.pk))
        terminals = (
            RazorpayPOSTerminal.objects.filter(facility=facility)
            .select_related("location__parent")
            .annotate(
                busy=Exists(
                    RazorpayPOSPayment.objects.filter(
                        terminal=OuterRef("pk"), status__in=RazorpayPOSPayment.ACTIVE
                    )
                )
            )
            .order_by("name", "created_date")
        )
        if not manager:
            terminals = terminals.filter(is_active=True)
        results = [
            POSTerminal.render(terminal, busy=terminal.busy, manager=manager)
            for terminal in terminals
        ]
        return Response({"count": len(results), "results": results})

    @extend_schema(
        description="Register a POS terminal for a facility.",
        request=POSTerminalCreateRequest,
        responses={201: POSTerminal},
    )
    def create(self, request):
        data = POSTerminalCreateRequest.model_validate(request.data)
        facility = _facility(data.facility)
        self._require_manager(facility)
        self._check_account_label(data.account_label, "")
        location = self._location(data.location, facility) if data.location else None
        # deployment-wide: a device can be registered to one facility only
        if RazorpayPOSTerminal.objects.filter(
            serial_number__iexact=data.serial_number,
            terminal_type=data.terminal_type,
        ).exists():
            raise self._serial_exists()
        try:
            with transaction.atomic():
                terminal = RazorpayPOSTerminal.objects.create(
                    facility=facility,
                    name=data.name,
                    serial_number=data.serial_number,
                    terminal_type=data.terminal_type,
                    account_label=data.account_label,
                    location=location,
                    is_active=data.is_active,
                    created_by=request.user,
                    updated_by=request.user,
                )
        except IntegrityError as exc:
            if "razorpay_pos_terminal_unique_serial" in str(exc):
                raise self._serial_exists() from None
            raise
        return Response(
            POSTerminal.render(terminal, busy=False, manager=True),
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        description=(
            "Change a terminal's name, account label (superusers), location or "
            "whether it is active. Only the keys sent are changed."
        ),
        request=POSTerminalUpdateRequest,
        responses={200: POSTerminal},
    )
    def partial_update(self, request, pk=None):
        terminal = self._terminal(pk)
        data = POSTerminalUpdateRequest.model_validate(request.data)
        sent = data.model_fields_set
        changed = []
        if "account_label" in sent:
            self._check_account_label(data.account_label, terminal.account_label)
            terminal.account_label = data.account_label
            changed.append("account_label")
        if "location" in sent:
            terminal.location = (
                self._location(data.location, terminal.facility)
                if data.location
                else None
            )
            changed.append("location")
        if "name" in sent:
            terminal.name = data.name
            changed.append("name")
        if "is_active" in sent:
            terminal.is_active = data.is_active
            changed.append("is_active")
        if changed:
            terminal.updated_by = request.user
            terminal.save(update_fields=[*changed, "updated_by", "modified_date"])
        busy = RazorpayPOSPayment.objects.filter(
            terminal=terminal, status__in=RazorpayPOSPayment.ACTIVE
        ).exists()
        return Response(POSTerminal.render(terminal, busy=busy, manager=True))

    @extend_schema(
        description=(
            "Remove a terminal. Refused while a payment holds it, and to "
            "non-superusers when it has an account label."
        ),
        responses={204: None},
    )
    def destroy(self, request, pk=None):
        terminal = self._terminal(pk)
        # registering it again would drop the label
        self._check_account_label("", terminal.account_label)
        pos.advance_clock(Q(terminal_id=terminal.pk))
        blocker = (
            RazorpayPOSPayment.objects.filter(
                terminal=terminal, status__in=RazorpayPOSPayment.ACTIVE
            )
            .select_related("invoice")
            .first()
        )
        if blocker is not None:
            raise _in_use(
                blocker, visible=can_see_payments(request.user, terminal.facility)
            )
        terminal.deleted = True
        terminal.updated_by = request.user
        terminal.save(update_fields=["deleted", "updated_by", "modified_date"])
        return Response(status=status.HTTP_204_NO_CONTENT)


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class POSPaymentViewSet(_POSViewSet):
    """Payments pushed to POS terminals.

    Not atomic: the service commits the payment before it calls the vendor and
    keeps no transaction open across a vendor call, so a request transaction
    around it would undo both.
    """

    def _authorize_view(self, facility) -> None:
        if not can_see_payments(self.request.user, facility):
            raise PermissionDenied("Cannot see the payments of this facility")

    def _payment(self, pk, *, collect: bool) -> RazorpayPOSPayment:
        key = _external_id(pk)
        row = (
            RazorpayPOSPayment.objects.select_related(
                "invoice__facility",
                "terminal__location",
                "created_by",
                "reconciliation",
            )
            .filter(external_id=key)
            .first()
            if key
            else None
        )
        if row is None:
            raise NotFound("POS payment not found")
        if collect:
            authorize(self.request.user, row.invoice.facility, WRITE_PERMISSION)
        else:
            self._authorize_view(row.invoice.facility)
        return row

    def _limit(self) -> int:
        value = self.request.query_params.get("limit")
        if value is None:
            return DEFAULT_LIST_LIMIT
        try:
            limit = int(value)
        except ValueError:
            limit = 0
        if not 1 <= limit <= MAX_LIST_LIMIT:
            raise pos.POSError(
                INVALID_REQUEST,
                f"limit must be a number from 1 to {MAX_LIST_LIMIT}.",
                field="limit",
            )
        return limit

    @extend_schema(
        description=(
            "An invoice's latest POS payments, newest first, with what a new one "
            "would ask for (`outstanding`), the payment still in progress and "
            "why a new one cannot be started (`blocked_code`)."
        ),
        responses={200: POSPaymentList},
    )
    def list(self, request):
        invoice = (
            Invoice.objects.select_related("facility")
            .filter(external_id=_query_id(request, "invoice"))
            .first()
        )
        if invoice is None:
            raise NotFound("Invoice not found")
        self._authorize_view(invoice.facility)
        limit = self._limit()
        # so active_payment_id does not name a payment whose hold has run out
        pos.advance_clock(Q(invoice_id=invoice.pk))
        rows = RazorpayPOSPayment.objects.filter(invoice=invoice)
        recent = rows.select_related(
            "invoice", "terminal", "created_by", "reconciliation"
        ).order_by("-created_date")[:limit]
        active = pos.active_payment(invoice)
        now = care_now()
        reachable = pos.vendor_reachable()
        return Response(
            POSPaymentList(
                count=rows.count(),
                results=[
                    render_payment(row, now=now, vendor_reachable=reachable)
                    for row in recent
                ],
                outstanding=max(pos.default_amount(invoice), ZERO),
                active_payment_id=active.external_id if active else None,
                blocked_code=pos.blocked_code(invoice),
            ).model_dump(mode="json")
        )

    @extend_schema(
        description=(
            "Push an amount (default: the outstanding, floored to paise) to a "
            "terminal. 201 with the payment, `pushed` or `unknown` when the push "
            "may have reached the terminal."
        ),
        request=POSPaymentCreateRequest,
        responses={201: POSPayment},
    )
    def create(self, request):
        data = POSPaymentCreateRequest.model_validate(request.data)
        invoice = (
            Invoice.objects.select_related("facility", "account")
            .filter(external_id=data.invoice)
            .first()
        )
        if invoice is None:
            raise pos.POSError(
                INVOICE_NOT_FOUND,
                "Invoice not found.",
                status_code=status.HTTP_404_NOT_FOUND,
                field="invoice",
            )
        authorize(request.user, invoice.facility, WRITE_PERMISSION)
        terminal = RazorpayPOSTerminal.objects.filter(external_id=data.terminal).first()
        if terminal is None:
            raise pos.POSError(
                pos.TERMINAL_NOT_FOUND,
                "Terminal not found.",
                status_code=status.HTTP_404_NOT_FOUND,
                field="terminal",
            )
        row = pos.create(request.user, invoice, terminal, data.amount, data.mode)
        return Response(
            render_payment(pos.get_payment(row.pk)), status=status.HTTP_201_CREATED
        )

    @extend_schema(
        description="The payment as CARE last knew it. Never asks the vendor.",
        responses={200: POSPayment},
    )
    def retrieve(self, request, pk=None):
        return Response(render_payment(self._payment(pk, collect=False)))

    @extend_schema(
        description=(
            "Bring the payment up to date: asks the vendor when a status check "
            "is due, records a payment that was made, cancels one that waited "
            "too long."
        ),
        request=None,
        responses={200: POSPayment},
    )
    @action(detail=True, methods=["POST"])
    def refresh(self, request, pk=None):
        row = self._payment(pk, collect=True)
        return Response(render_payment(pos.refresh(row.pk, source=pos.HTTP)))

    @extend_schema(
        description=(
            "Ask for the payment to be withdrawn from the terminal. Idempotent. "
            "A customer who has paid already is still recorded."
        ),
        request=None,
        responses={200: POSPayment},
    )
    @action(detail=True, methods=["POST"])
    def cancel(self, request, pk=None):
        row = self._payment(pk, collect=True)
        return Response(render_payment(pos.cancel(row.pk, request.user)))
