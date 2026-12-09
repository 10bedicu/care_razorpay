"""Shared setup for the POS tests.

The developer's care/.env (real sandbox credentials and host) is loaded into
every test process, so every RAZORPAY_POS_* setting is overridden here and the
HTTP layer is patched to refuse: a test that forgets to mock the vendor fails
instead of reaching it. Every credential, id and serial below is fake.
"""

import io
import itertools
import json
from decimal import Decimal
from unittest.mock import patch

import requests
from care_razorpay.models import RazorpayPOSPayment, RazorpayPOSTerminal
from care_razorpay.pos_credentials import SOURCE_DEPLOYMENT, POSCredentials
from care_razorpay.settings import DEFAULTS
from care_razorpay.utils import ezetap
from django.conf import settings as django_settings
from django.core.cache import cache
from django.test import override_settings
from model_bakery import baker

from care.emr.models.invoice import Invoice
from care.emr.models.payment_reconciliation import PaymentReconciliation
from care.emr.resources.invoice.spec import InvoiceStatusOptions
from care.emr.resources.payment_reconciliation.spec import (
    PaymentReconciliationOutcomeOptions,
    PaymentReconciliationStatusOptions,
    PaymentReconciliationTypeOptions,
)
from care.utils.tests.base import CareAPITestBase

FAKE_BASE_URL = "https://pos-vendor.invalid"
FAKE_USERNAME = "fake-pos-user"
FAKE_API_KEY = "fake-pos-app-key-for-tests"
FAKE_ORG_CODE = "FAKE_ORG"
FAKE_SESSION_KEY = "fake-session-key-0000"
FAKE_SERIAL = "0000000001"
# the vendor's id format: yyMMddHHmmssSSS + "E" + 9 digits
FAKE_REQUEST_ID = "261208000000000E010000001"
FAKE_TXN_ID = "261208000000000E020000001"

# every POS setting at its default, credentials and host empty
POS_SETTINGS = {
    name: value for name, value in DEFAULTS.items() if name.startswith("RAZORPAY_POS_")
}
CONFIGURED = {
    "RAZORPAY_POS_BASE_URL": FAKE_BASE_URL,
    "RAZORPAY_POS_USERNAME": FAKE_USERNAME,
    "RAZORPAY_POS_APP_KEY": FAKE_API_KEY,
}
CREDS = POSCredentials(
    username=FAKE_USERNAME, api_key=FAKE_API_KEY, source=SOURCE_DEPLOYMENT
)


# Bodies as the demo host sent them to a real Android terminal (ids replaced).
# Pay accepted: nothing but the id.
LIVE_PAY_ACCEPTED = {"success": True, "p2pRequestId": FAKE_REQUEST_ID}
# Another notification is pending on the device (also on a reused reference).
LIVE_PAY_DEVICE_BUSY = {
    "success": False,
    "errorCode": "EZETAP_0000623",
    "errorMessage": "Device is busy with pending notification.",
    "message": "Device is busy with pending notification.",
    "realCode": "P2P_DEVICE_BUSY_WITH_PENDING_NOTIFICATION",
}
LIVE_PAY_DEVICE_NOT_FOUND = {
    "success": False,
    "errorCode": "EZETAP_0000382",
    "errorMessage": "Device not found.",
    "realCode": "P2P_DEVICE_NOT_FOUND",
}
LIVE_PAY_MODE_NOT_FOUND = {
    "success": False,
    "errorCode": "EZETAP_6000001",
    "errorMessage": "No such payment mode exists.",
    "realCode": "PAYMENT_MODE_NOT_FOUND",
}
LIVE_PAY_REFERENCE_EMPTY = {
    "success": False,
    "errorCode": "EZETAP_0000387",
    "errorMessage": "ExternalRefNumber field is empty.",
    "realCode": "P2P_EXT_REF_NUM_EMPTY",
}
LIVE_AUTH_FAILED = {
    "success": False,
    "errorCode": "EZETAP_0000073",
    "errorMessage": "Authentication failed.",
    "realCode": "AUTH_FAILED",
}
_LIVE_STATUS_FLAGS = {
    "states": [],
    "sessionKey": FAKE_SESSION_KEY,
    "username": FAKE_USERNAME,
    "callTC": False,
    "callbackEnabled": False,
    "cardHolderCurrencyExponent": 0,
    "customerNameAvailable": False,
    "dccOpted": False,
    "enableRki": False,
    "externalDevice": False,
    "manualRefund": False,
    "maximumPayAttemptsAllowed": 1,
    "maximumSuccessfulPaymentAllowed": 1,
    "middlewareStanNumber": 0,
    "noExpiryFlag": False,
    "onlineRefundable": False,
    "otpRequired": False,
    "processCronOutput": False,
    "redirect": False,
    "refundable": False,
    "reload": False,
    "shouldRoundOffConvertedAmount": False,
    "shouldRoundOffExchangeRate": False,
    "signReqd": False,
    "signable": False,
    "tipAdjusted": False,
    "tipEnabled": False,
    "twoStepConfirmPreAuth": False,
    "voidable": False,
}
# While the notification waits on the terminal: no "status" key at all.
LIVE_STATUS_WAITING = {
    "success": True,
    "messageCode": "P2P_DEVICE_RECEIVED",
    "message": "Notification has been received on POS Device.",
    "realCode": "P2P_DEVICE_RECEIVED",
    "abstractPaymentStatus": "PROCESSING",
    "p2pRequestId": FAKE_REQUEST_ID,
    **_LIVE_STATUS_FLAGS,
}
# After our cancel was accepted. abstractPaymentStatus says FAILED; it decides nothing.
LIVE_STATUS_CANCELLED = {
    "success": True,
    "messageCode": "P2P_STATUS_IN_CANCELED_FROM_EXTERNAL_SYSTEM",
    "message": "PushToPay Notification has been Canceled from Billing/External System.",
    "realCode": "P2P_STATUS_IN_CANCELED_FROM_EXTERNAL_SYSTEM",
    "abstractPaymentStatus": "FAILED",
    "p2pRequestId": FAKE_REQUEST_ID,
    **_LIVE_STATUS_FLAGS,
}
# Status of an id the vendor does not know; it echoes our id back.
LIVE_STATUS_NOT_FOUND = {
    "success": False,
    "errorCode": "EZETAP_0000383",
    "errorMessage": "Notification not found for this refNumber",
    "realCode": "P2P_NOTIFICATION_NOT_FOUND",
    "p2pRequestId": FAKE_REQUEST_ID,
    "sessionKey": FAKE_SESSION_KEY,
    "username": FAKE_USERNAME,
}
# Status asked without origP2pRequestId: there is no lookup by reference.
LIVE_STATUS_REQUEST_MISSING = {
    "success": False,
    "errorCode": "EZETAP_0000603",
    "errorMessage": "Original P2P request is missing.",
    "realCode": "P2P_ORIGINAL_P2P_REQUEST_IS_MISSING",
}
LIVE_CANCEL_ACCEPTED = {"success": True, "amount": 1.0, "p2pRequestId": FAKE_REQUEST_ID}
LIVE_CANCEL_DUPLICATE = {
    "success": False,
    "errorCode": "EZETAP_0000607",
    "errorMessage": "Cancellation already initiated, Duplicate Request",
    "message": "Cancellation already initiated, Duplicate Request",
    "realCode": "P2P_DUPLICATE_CANCEL_REQUEST",
    "amount": 1.0,
    "p2pRequestId": FAKE_REQUEST_ID,
}
LIVE_CANCEL_NOT_FOUND = {
    "success": False,
    "errorCode": "EZETAP_0000604",
    "errorMessage": "Original request not found for cancel.",
    "realCode": "P2P_ORIGINAL_REQUEST_NOT_FOUND_FOR_CANCEL",
}

# Values that must never be stored, returned or logged.
SENSITIVE_VALUES = {
    "sessionKey": FAKE_SESSION_KEY,
    "username": FAKE_USERNAME,
    "formattedPan": "4111-11XX-XXXX-4242",
    "paymentCardBin": "411111",
    "customerName": "FAKE CUSTOMER",
    "customerMobile": "9000000001",
    "payerName": "FAKE PAYER",
    "nameOnCard": "FAKE CARDHOLDER",
    "latitude": "12.9716001",
    "longitude": "77.5946001",
    "deviceSerial": "SERIAL-ON-RECEIPT",
    "customerReceiptUrl": "https://receipt.invalid/customer",
    "receiptUrl": "https://receipt.invalid/merchant",
}


def doc_authorized_body(reference: str, request_id=FAKE_REQUEST_ID, **overrides):
    """The vendor document's AUTHORIZED sample, filled in. Not yet seen live."""
    return {
        "success": True,
        "messageCode": "P2P_DEVICE_TXN_DONE",
        "message": "Transaction done on device, Please look at Txn status.",
        "realCode": "P2P_DEVICE_TXN_DONE",
        "setting": {},
        "apps": [],
        "amount": 450.5,
        "amountAdditional": 0.0,
        "amountOriginal": 450.5,
        "amountCashBack": 0.0,
        "authCode": "AUTH01",
        "batchNumber": "1",
        "cardLastFourDigit": "4242",
        "currencyCode": "INR",
        "externalRefNumber": reference,
        "externalRefNumber2": "INV-POS",
        "externalRefNumbers": [""],
        "txnId": FAKE_TXN_ID,
        "merchantName": "Fake merchant",
        "mid": "MID000000001",
        "nonceStatus": "CLOSED",
        "orgCode": FAKE_ORG_CODE,
        "paymentCardBrand": "VISA",
        "paymentCardType": "CREDIT",
        "paymentMode": "CARD",
        "postingDate": 1765181429000,
        "rrNumber": "RR0000001",
        "settlementStatus": "PENDING",
        "status": "AUTHORIZED",
        "states": ["AUTHORIZED"],
        "tid": "TID00001",
        "txnType": "CHARGE",
        "chargeSlipDate": "2026-12-08T13:40:29+0530",
        "readableChargeSlipDate": "08/12/2026 13:40:29",
        "createdTime": 1765181425000,
        "totalAmount": 0,
        "cardType": "VISA",
        "p2pRequestId": request_id,
        "mode": "ALL",
        **SENSITIVE_VALUES,
        **overrides,
    }


def doc_declined_body(reference: str, request_id=FAKE_REQUEST_ID, **overrides):
    """The vendor document's declined-card sample (demo amount 531), filled in."""
    return doc_authorized_body(
        reference,
        request_id,
        **{
            "errorCode": "EZETAP_1000003",
            "errorMessage": "Card Declined. Please try again. If the problem "
            "persists, please try another card or contact card issuer.",
            "amount": 531.0,
            "amountOriginal": 531.0,
            "authCode": "N/A",
            "rrNumber": "N/A",
            "settlementStatus": "FAILED",
            "status": "FAILED",
            "states": ["FAILED"],
            "totalAmount": 531.0,
            **overrides,
        },
    )


def vendor_response(body, http_status: int = 200, headers=None) -> requests.Response:
    """A real requests.Response carrying ``body`` (a dict, or raw bytes)."""
    response = requests.Response()
    response.status_code = http_status
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    response.raw = io.BytesIO(content)
    response.encoding = "utf-8"
    response.headers.update(headers or {"Content-Type": "application/json"})
    response.url = FAKE_BASE_URL
    return response


def result(state: str, **fields) -> ezetap.POSResult:
    """A POSResult for patching the client in service tests."""
    fields.setdefault(
        "ok", state not in (ezetap.ERROR, ezetap.NOT_FOUND, ezetap.MISMATCH)
    )
    return ezetap.POSResult(state=state, **fields)


class PosSettingsMixin:
    """POS settings pinned to their defaults (not configured) and no network."""

    def setUp(self):
        super().setUp()
        # throttles, claims and the vendor-down flag live in the cache
        cache.clear()
        self.pos_settings(**POS_SETTINGS)
        self.unmocked_vendor_calls = []
        patcher = patch(
            "care_razorpay.utils.ezetap.requests.post",
            side_effect=self._unmocked_vendor_call,
        )
        self.vendor_post = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._assert_no_unmocked_vendor_call)

    def pos_settings(self, **values):
        """Override plug settings for the rest of the test (later calls win)."""
        unknown = set(values) - set(DEFAULTS)
        if unknown:
            msg = f"Not plug settings: {sorted(unknown)}"
            raise AssertionError(msg)
        configs = django_settings.PLUGIN_CONFIGS
        override = override_settings(
            PLUGIN_CONFIGS={
                **configs,
                "care_razorpay": {**configs.get("care_razorpay", {}), **values},
            }
        )
        override.enable()
        self.addCleanup(override.disable)

    def configure_pos(self, **values):
        """Deployment-wide fake credentials and host."""
        self.pos_settings(**{**CONFIGURED, **values})

    def vendor_answers(self, *answers):
        """The next vendor calls get these: bodies, Responses or exceptions.

        A call beyond them counts as unmocked.
        """
        queue = [
            answer
            if isinstance(answer, BaseException | requests.Response)
            else vendor_response(answer)
            for answer in answers
        ]

        def answer_next(url, *args, **kwargs):
            if not queue:
                return self._unmocked_vendor_call(url)
            answer = queue.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        self.vendor_post.side_effect = answer_next

    def sent_body(self, call: int = -1) -> dict:
        return self.vendor_post.call_args_list[call].kwargs["json"]

    def _unmocked_vendor_call(self, url, *args, **kwargs):
        self.unmocked_vendor_calls.append(url)
        msg = "POS vendor called without a mock"
        raise AssertionError(msg)

    def _assert_no_unmocked_vendor_call(self):
        if self.unmocked_vendor_calls:
            self.fail(f"Unmocked POS vendor calls: {self.unmocked_vendor_calls}")


_serials = itertools.count(1)


class PosTestBase(PosSettingsMixin, CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.user = self.create_super_user()
        self.facility = self.create_facility(self.user)
        self.patient = self.create_patient(phone_number="+919999999999")
        self.account = baker.make(
            "emr.Account", facility=self.facility, patient=self.patient
        )

    def make_invoice(self, number="INV-POS", total=Decimal(100), **fields) -> Invoice:
        return baker.make(
            Invoice,
            facility=self.facility,
            patient=self.patient,
            account=self.account,
            status=InvoiceStatusOptions.issued.value,
            total_gross=total,
            number=number,
            title="Consultation",
            **fields,
        )

    def make_terminal(self, serial=None, **fields) -> RazorpayPOSTerminal:
        serial = serial or f"FAKE{next(_serials):06d}"
        fields.setdefault("facility", self.facility)
        fields.setdefault("name", f"Counter {serial[-4:]}")
        fields.setdefault("terminal_type", RazorpayPOSTerminal.Type.ANDROID)
        return RazorpayPOSTerminal.objects.create(serial_number=serial, **fields)

    def make_pos_payment(self, invoice=None, terminal=None, **fields):
        fields.setdefault("amount", Decimal(100))
        fields.setdefault("mode", "ALL")
        fields.setdefault("created_by", self.user)
        return RazorpayPOSPayment.objects.create(
            invoice=invoice or self.make_invoice(),
            terminal=terminal or self.make_terminal(),
            **fields,
        )

    def make_reconciliation(self, invoice, amount=Decimal(100), reference="ref"):
        return baker.make(
            PaymentReconciliation,
            facility=self.facility,
            account=self.account,
            target_invoice=invoice,
            reconciliation_type=PaymentReconciliationTypeOptions.payment.value,
            status=PaymentReconciliationStatusOptions.active.value,
            outcome=PaymentReconciliationOutcomeOptions.complete.value,
            amount=amount,
            tendered_amount=amount,
            returned_amount=Decimal(0),
            is_credit_note=False,
            reference_number=reference,
        )
