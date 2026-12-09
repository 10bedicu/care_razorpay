import logging
from datetime import UTC, datetime
from decimal import Decimal
from http.client import RemoteDisconnected
from unittest.mock import patch

import requests
from care_razorpay.models import RazorpayPOSTerminal
from care_razorpay.settings import DEFAULTS, REQUIRED_SETTINGS
from care_razorpay.settings import plugin_settings as settings
from care_razorpay.utils import ezetap
from care_razorpay.utils.ezetap import POSUnreachable
from django.test import SimpleTestCase
from urllib3.connection import HTTPSConnection
from urllib3.exceptions import (
    MaxRetryError,
    NameResolutionError,
    NewConnectionError,
    ProtocolError,
)
from urllib3.exceptions import SSLError as Urllib3SSLError

from care_razorpay import pos_credentials
from tests.pos_base import (
    CREDS,
    FAKE_API_KEY,
    FAKE_BASE_URL,
    FAKE_ORG_CODE,
    FAKE_REQUEST_ID,
    FAKE_SESSION_KEY,
    FAKE_TXN_ID,
    FAKE_USERNAME,
    LIVE_AUTH_FAILED,
    LIVE_CANCEL_ACCEPTED,
    LIVE_CANCEL_DUPLICATE,
    LIVE_CANCEL_NOT_FOUND,
    LIVE_PAY_ACCEPTED,
    LIVE_PAY_DEVICE_BUSY,
    LIVE_PAY_DEVICE_NOT_FOUND,
    LIVE_PAY_MODE_NOT_FOUND,
    LIVE_PAY_REFERENCE_EMPTY,
    LIVE_STATUS_CANCELLED,
    LIVE_STATUS_NOT_FOUND,
    LIVE_STATUS_REQUEST_MISSING,
    LIVE_STATUS_WAITING,
    SENSITIVE_VALUES,
    PosSettingsMixin,
    doc_authorized_body,
    doc_declined_body,
    vendor_response,
)

REFERENCE = "0123456789abcdef0123456789abcdef"
DEVICE_ID = "0000000001|ezetap_android"
LOGGER = "care_razorpay.utils.ezetap"


def _refused():
    reason = NewConnectionError(
        HTTPSConnection("pos-vendor.invalid"), "Connection refused"
    )
    return requests.ConnectionError(MaxRetryError(None, "/", reason))


def _unresolved():
    reason = NameResolutionError(
        "pos-vendor.invalid", HTTPSConnection("pos-vendor.invalid"), OSError()
    )
    return requests.ConnectionError(MaxRetryError(None, "/", reason))


def _reset_after_send():
    return requests.ConnectionError(
        ProtocolError("Connection aborted.", RemoteDisconnected("closed"))
    )


class GatewayTestBase(PosSettingsMixin, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.configure_pos()

    def push(self, **kwargs):
        kwargs = {
            "device_id": DEVICE_ID,
            "amount": Decimal("450.50"),
            "reference": REFERENCE,
            "invoice_number": "INV-POS",
            "mode": "ALL",
            **kwargs,
        }
        return ezetap.push(CREDS, **kwargs)

    def status(self, request_id=FAKE_REQUEST_ID, **kwargs):
        return ezetap.status(
            CREDS, request_id=request_id, expected_reference=REFERENCE, **kwargs
        )

    def cancel(self, request_id=FAKE_REQUEST_ID):
        return ezetap.cancel(CREDS, request_id=request_id, device_id=DEVICE_ID)

    def status_of(self, body, **kwargs):
        self.vendor_answers(body)
        return self.status(**kwargs)


class TestHarness(GatewayTestBase):
    def test_a_call_without_a_mock_never_reaches_the_network(self):
        with self.assertRaises(POSUnreachable):
            self.push()

        self.assertEqual(
            self.unmocked_vendor_calls, [f"{FAKE_BASE_URL}{ezetap.PAY_PATH}"]
        )
        self.unmocked_vendor_calls.clear()  # made on purpose here

    def test_a_call_beyond_the_planned_answers_is_unmocked(self):
        self.vendor_answers(LIVE_PAY_ACCEPTED)
        self.push()

        with self.assertRaises(POSUnreachable):
            self.push()

        self.assertEqual(len(self.unmocked_vendor_calls), 1)
        self.unmocked_vendor_calls.clear()  # made on purpose here


class TestRequests(GatewayTestBase):
    def test_pay_sends_only_the_vendor_fields(self):
        self.vendor_answers(LIVE_PAY_ACCEPTED)

        self.push()

        args, kwargs = self.vendor_post.call_args
        self.assertEqual(args, (f"{FAKE_BASE_URL}{ezetap.PAY_PATH}",))
        self.assertEqual(
            kwargs["json"],
            {
                "username": FAKE_USERNAME,
                "appKey": FAKE_API_KEY,
                "amount": "450.50",
                "externalRefNumber": REFERENCE,
                "externalRefNumber2": "INV-POS",
                "pushTo": {"deviceId": DEVICE_ID},
                "mode": "ALL",
            },
        )
        self.assertEqual(kwargs["timeout"], (3, 8))
        self.assertFalse(kwargs["allow_redirects"])

    def test_pay_adds_org_code_and_account_label_only_when_set(self):
        creds = pos_credentials.POSCredentials(
            username=FAKE_USERNAME, api_key=FAKE_API_KEY, org_code=FAKE_ORG_CODE
        )
        self.vendor_answers(LIVE_PAY_ACCEPTED)

        ezetap.push(
            creds,
            device_id=DEVICE_ID,
            amount=Decimal(1),
            reference=REFERENCE,
            invoice_number="",
            mode="UPI",
            account_label="COUNTER_2",
        )

        body = self.sent_body()
        self.assertEqual(body["orgCode"], FAKE_ORG_CODE)
        self.assertEqual(body["accountLabel"], "COUNTER_2")
        self.assertNotIn("externalRefNumber2", body)
        self.assertEqual(body["amount"], "1.00")

    def test_amount_is_sent_with_two_decimals(self):
        for amount, sent in (
            (Decimal(450), "450.00"),
            (Decimal("450.5"), "450.50"),
            (Decimal("450.000"), "450.00"),
            (Decimal("0.01"), "0.01"),
        ):
            with self.subTest(amount=amount):
                self.vendor_answers(LIVE_PAY_ACCEPTED)
                self.push(amount=amount)
                self.assertEqual(self.sent_body()["amount"], sent)

    def test_amounts_that_need_rounding_or_are_not_positive_are_refused(self):
        for amount in (Decimal(0), Decimal("0.00"), Decimal(-1), Decimal("1.005")):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                self.push(amount=amount)
        self.vendor_post.assert_not_called()

    def test_reference_must_fit_the_vendor_limit(self):
        for reference in ("", "r" * 57):
            with self.subTest(length=len(reference)), self.assertRaises(ValueError):
                self.push(reference=reference)
        self.vendor_post.assert_not_called()

    def test_long_invoice_number_is_cut_to_the_vendor_limit(self):
        self.vendor_answers(LIVE_PAY_ACCEPTED)

        self.push(invoice_number="N" * 80)

        self.assertEqual(self.sent_body()["externalRefNumber2"], "N" * 56)

    def test_invoice_number_characters_a_reference_may_not_carry_are_replaced(self):
        for number, sent in (
            ("INV/26-27/0001", "INV-26-27-0001"),
            ("Bill No. 7 #A", "Bill No- 7 -A"),
            ("OP_2026 12-1", "OP_2026 12-1"),
        ):
            with self.subTest(number=number):
                self.vendor_answers(LIVE_PAY_ACCEPTED)
                self.push(invoice_number=number)
                self.assertEqual(self.sent_body()["externalRefNumber2"], sent)

    def test_org_code_goes_with_the_push_only(self):
        creds = pos_credentials.POSCredentials(
            username=FAKE_USERNAME, api_key=FAKE_API_KEY, org_code=FAKE_ORG_CODE
        )
        self.vendor_answers(LIVE_STATUS_WAITING, LIVE_CANCEL_ACCEPTED)

        ezetap.status(creds, request_id=FAKE_REQUEST_ID, expected_reference=REFERENCE)
        ezetap.cancel(creds, request_id=FAKE_REQUEST_ID, device_id=DEVICE_ID)

        credentials = {"username": FAKE_USERNAME, "appKey": FAKE_API_KEY}
        self.assertEqual(
            self.sent_body(0), {**credentials, "origP2pRequestId": FAKE_REQUEST_ID}
        )
        self.assertEqual(
            self.sent_body(1),
            {
                **credentials,
                "origP2pRequestId": FAKE_REQUEST_ID,
                "pushTo": {"deviceId": DEVICE_ID},
            },
        )

    def test_device_id_suffix_and_modes_per_terminal_type(self):
        android = RazorpayPOSTerminal(serial_number="AbC-12_3", terminal_type="android")
        soundbox = RazorpayPOSTerminal(
            serial_number="AbC-12_3", terminal_type="soundbox"
        )

        self.assertEqual(android.device_id, "AbC-12_3|ezetap_android")
        self.assertEqual(soundbox.device_id, "AbC-12_3|razorpay_pos_soundbox")
        self.assertEqual(android.modes, ("ALL", "CARD", "UPI", "BHARATQR"))
        self.assertEqual(android.default_mode, "ALL")
        self.assertEqual(soundbox.modes, ("UPI",))
        self.assertEqual(soundbox.default_mode, "UPI")
        self.assertEqual(android.serial_last4, "12_3")

    def test_status_body_and_read_timeout(self):
        self.vendor_answers(LIVE_STATUS_WAITING, LIVE_STATUS_WAITING)

        self.status(read_timeout=4)
        self.status()

        args, kwargs = self.vendor_post.call_args_list[0]
        self.assertEqual(args, (f"{FAKE_BASE_URL}{ezetap.STATUS_PATH}",))
        self.assertEqual(
            kwargs["json"],
            {
                "username": FAKE_USERNAME,
                "appKey": FAKE_API_KEY,
                "origP2pRequestId": FAKE_REQUEST_ID,
            },
        )
        self.assertEqual(kwargs["timeout"], (3, 4))
        self.assertEqual(self.vendor_post.call_args.kwargs["timeout"], (3, 8))

    def test_cancel_body_and_path_setting(self):
        self.pos_settings(
            RAZORPAY_POS_BASE_URL=f"{FAKE_BASE_URL}/",
            RAZORPAY_POS_CANCEL_PATH="/api/3.0/p2p/cancel",
        )
        self.vendor_answers(LIVE_CANCEL_ACCEPTED)

        self.cancel()

        args, kwargs = self.vendor_post.call_args
        self.assertEqual(args, (f"{FAKE_BASE_URL}/api/3.0/p2p/cancel",))
        self.assertEqual(
            kwargs["json"],
            {
                "username": FAKE_USERNAME,
                "appKey": FAKE_API_KEY,
                "origP2pRequestId": FAKE_REQUEST_ID,
                "pushTo": {"deviceId": DEVICE_ID},
            },
        )
        self.assertFalse(kwargs["allow_redirects"])

    def test_default_cancel_path(self):
        self.vendor_answers(LIVE_CANCEL_ACCEPTED)

        self.cancel()

        self.assertEqual(
            self.vendor_post.call_args.args,
            (f"{FAKE_BASE_URL}/api/3.0/p2padapter/cancel",),
        )


class TestPushResults(GatewayTestBase):
    def test_accepted_push(self):
        self.vendor_answers(LIVE_PAY_ACCEPTED)

        result = self.push()

        self.assertTrue(result.ok)
        self.assertEqual(result.state, ezetap.PENDING)
        self.assertEqual(result.request_id, FAKE_REQUEST_ID)
        self.assertEqual(result.error, "")

    def test_device_busy_puts_nothing_on_the_terminal(self):
        self.vendor_answers(LIVE_PAY_DEVICE_BUSY)

        result = self.push()

        self.assertFalse(result.ok)
        self.assertEqual(result.state, ezetap.FAILED)
        self.assertEqual(result.error, "terminal_busy_at_vendor")
        self.assertEqual(result.vendor_code, "EZETAP_0000623")
        self.assertEqual(result.real_code, "P2P_DEVICE_BUSY_WITH_PENDING_NOTIFICATION")
        self.assertEqual(result.message, "Device is busy with pending notification.")
        self.assertEqual(result.request_id, "")

    def test_live_rejections(self):
        for body, error in (
            (LIVE_PAY_DEVICE_NOT_FOUND, "terminal_not_registered"),
            (LIVE_PAY_MODE_NOT_FOUND, "mode_not_enabled"),
            (LIVE_AUTH_FAILED, "credentials_rejected"),
            (LIVE_PAY_REFERENCE_EMPTY, "vendor_rejected"),
        ):
            with self.subTest(code=body["errorCode"]):
                self.vendor_answers(body)
                result = self.push()
                self.assertEqual((result.state, result.error), (ezetap.FAILED, error))

    def test_every_rejection_code(self):
        for code, error in ezetap.REJECTION_CODES.items():
            with self.subTest(code=code):
                self.vendor_answers({"success": False, "errorCode": code})
                result = self.push()
                self.assertEqual((result.state, result.error), (ezetap.FAILED, error))

    def test_symbolic_code_alone_is_understood(self):
        self.vendor_answers(
            {
                "success": False,
                "realCode": "P2P_DEVICE_BUSY_WITH_PENDING_NOTIFICATION",
            }
        )

        self.assertEqual(self.push().error, "terminal_busy_at_vendor")

    def test_unlisted_vendor_code_is_a_rejection(self):
        self.vendor_answers({"success": False, "errorCode": "EZETAP_0000999"})

        result = self.push()

        self.assertEqual(
            (result.state, result.error), (ezetap.FAILED, "vendor_rejected")
        )

    def test_answers_that_may_have_reached_the_terminal_are_unconfirmed(self):
        answers = [
            {"success": False, "errorCode": code}
            for code in sorted(ezetap.UNCONFIRMED_PUSH_CODES)
        ] + [
            {"success": True},
            {"success": True, "p2pRequestId": ""},
            {"success": False},
            {"success": False, "errorMessage": "something went wrong"},
            {"success": False, "errorCode": "JAVA_EXCEPTION_CAUGHT"},
            {"success": "true", "p2pRequestId": FAKE_REQUEST_ID},
        ]
        for body in answers:
            with self.subTest(body=body):
                self.vendor_answers(body)
                result = self.push()
                self.assertFalse(result.ok)
                self.assertEqual(result.state, ezetap.ERROR)
                self.assertEqual(result.error, ezetap.PUSH_UNCONFIRMED)

    def test_refusal_that_carries_an_id_keeps_it_and_is_unconfirmed(self):
        self.vendor_answers(
            {
                "success": False,
                "errorCode": "EZETAP_0000623",
                "p2pRequestId": FAKE_REQUEST_ID,
            }
        )

        result = self.push()

        self.assertEqual(result.error, ezetap.PUSH_UNCONFIRMED)
        self.assertEqual(result.request_id, FAKE_REQUEST_ID)

    def test_vendor_error_on_a_404_is_unconfirmed(self):
        self.vendor_answers(
            vendor_response(
                {"success": False, "errorCode": "JAVA_EXCEPTION_CAUGHT"}, 404
            )
        )

        self.assertEqual(self.push().error, ezetap.PUSH_UNCONFIRMED)

    def test_vendor_rejection_on_a_4xx_is_still_read(self):
        self.vendor_answers(vendor_response(LIVE_AUTH_FAILED, 401))

        self.assertEqual(self.push().error, "credentials_rejected")


class TestStatusResults(GatewayTestBase):
    def test_waiting_on_the_terminal(self):
        result = self.status_of(LIVE_STATUS_WAITING)

        self.assertTrue(result.ok)
        self.assertEqual(result.state, ezetap.PENDING)
        self.assertEqual(result.txn_status, "")
        self.assertEqual(result.message_code, "P2P_DEVICE_RECEIVED")
        self.assertEqual(result.vendor_stage, "received")
        self.assertEqual(result.request_id, FAKE_REQUEST_ID)
        self.assertEqual(result.details, {"abstract_status": "PROCESSING"})
        self.assertIsNone(result.amount)

    def test_cancelled_from_care(self):
        result = self.status_of(LIVE_STATUS_CANCELLED)

        self.assertEqual(result.state, ezetap.CANCELLED)
        self.assertEqual(result.error, "")
        self.assertEqual(result.details, {"abstract_status": "FAILED"})

    def test_cancelled_on_the_device(self):
        result = self.status_of(
            {**LIVE_STATUS_WAITING, "messageCode": "P2P_DEVICE_CANCELED"}
        )

        self.assertEqual(result.state, ezetap.CANCELLED)

    def test_authorized_wins_over_a_closing_message_code(self):
        # a cancel or an expiry that lost the race to the customer's payment
        for code in (
            "P2P_STATUS_IN_CANCELED_FROM_EXTERNAL_SYSTEM",
            "P2P_DEVICE_CANCELED",
            "P2P_STATUS_IN_EXPIRED",
        ):
            with self.subTest(code=code):
                result = self.status_of(
                    doc_authorized_body(REFERENCE, messageCode=code, realCode=code)
                )
                self.assertEqual(result.state, ezetap.PAID)

    def test_a_pending_transaction_stays_open_whatever_the_notification_says(self):
        for txn_status, code, state in (
            ("PENDING", "P2P_DEVICE_CANCELED", ezetap.PENDING),
            ("TC_PENDING", "P2P_STATUS_IN_EXPIRED", ezetap.PENDING),
            (
                "PENDING",
                "P2P_STATUS_IN_CANCELED_FROM_EXTERNAL_SYSTEM",
                ezetap.PENDING,
            ),
            # a reversal on its way is not a payment still to come
            ("VOID_PENDING", "P2P_DEVICE_CANCELED", ezetap.REVERSED),
            ("REVERSAL_PENDING", "P2P_STATUS_IN_EXPIRED", ezetap.REVERSED),
        ):
            with self.subTest(status=txn_status, code=code):
                result = self.status_of(
                    {
                        **LIVE_STATUS_WAITING,
                        "status": txn_status,
                        "messageCode": code,
                        "realCode": code,
                    }
                )
                self.assertEqual(result.state, state)

    def test_abstract_status_never_decides(self):
        for abstract in ("FAILED", "SUCCESS", "AUTHORIZED", "CANCELLED"):
            with self.subTest(abstract=abstract):
                result = self.status_of(
                    {**LIVE_STATUS_WAITING, "abstractPaymentStatus": abstract}
                )
                self.assertEqual(result.state, ezetap.PENDING)

    def test_unknown_request(self):
        result = self.status_of(LIVE_STATUS_NOT_FOUND)

        self.assertFalse(result.ok)
        self.assertEqual(result.state, ezetap.NOT_FOUND)
        self.assertEqual(result.vendor_code, "EZETAP_0000383")

    def test_paid(self):
        result = self.status_of(doc_authorized_body(REFERENCE))

        self.assertTrue(result.ok)
        self.assertEqual(result.state, ezetap.PAID)
        self.assertEqual(result.txn_status, "AUTHORIZED")
        self.assertEqual(result.vendor_stage, "done")
        self.assertTrue(result.reference_matches)
        self.assertEqual(result.txn_id, FAKE_TXN_ID)
        self.assertEqual(result.amount, Decimal("450.50"))
        self.assertEqual(result.tip_amount, Decimal("0.00"))
        self.assertEqual(result.cashback_amount, Decimal("0.00"))
        self.assertEqual(result.currency, "INR")
        self.assertEqual(result.payment_mode, "CARD")
        self.assertEqual(result.card_type, "CREDIT")
        self.assertEqual(result.auth_code, "AUTH01")
        self.assertEqual(result.paid_at, datetime(2026, 12, 8, 8, 10, 29, tzinfo=UTC))
        self.assertEqual(
            result.details,
            {
                "txn_id": FAKE_TXN_ID,
                "rrn": "RR0000001",
                "auth_code": "AUTH01",
                "payment_mode": "CARD",
                "card_brand": "VISA",
                "card_type": "CREDIT",
                "card_last4": "4242",
                "tid": "TID00001",
                "mid": "MID000000001",
                "paid_at": "2026-12-08T13:40:29+05:30",
            },
        )

    def test_paid_under_another_reference_still_settles_but_says_so(self):
        result = self.status_of(doc_authorized_body("someone-elses-reference"))

        self.assertEqual(result.state, ezetap.PAID)
        self.assertFalse(result.reference_matches)
        self.assertEqual(result.reference, "someone-elses-reference")

    def test_reference_compares_case_insensitively_and_absent_is_not_a_mismatch(self):
        for echoed in (REFERENCE.upper(), "", None):
            with self.subTest(echoed=echoed):
                result = self.status_of(
                    doc_authorized_body(REFERENCE, externalRefNumber=echoed)
                )
                self.assertTrue(result.reference_matches)

    def test_another_request_never_settles(self):
        for body in (
            doc_authorized_body(REFERENCE, request_id="261208000000000E010009999"),
            {**LIVE_STATUS_WAITING, "p2pRequestId": "261208000000000E010009999"},
        ):
            with self.subTest(status=body.get("status")):
                self.assertEqual(self.status_of(body).state, ezetap.MISMATCH)

    def test_reversed_statuses(self):
        for txn_status in sorted(ezetap.REVERSED_STATUSES):
            with self.subTest(status=txn_status):
                result = self.status_of(
                    doc_authorized_body(REFERENCE, status=txn_status)
                )
                self.assertEqual(result.state, ezetap.REVERSED)
                self.assertEqual(result.error, ezetap.PAYMENT_DECLINED)

    def test_declined(self):
        result = self.status_of(doc_declined_body(REFERENCE))

        self.assertTrue(result.ok)
        self.assertEqual(result.state, ezetap.FAILED)
        self.assertEqual(result.error, ezetap.PAYMENT_DECLINED)
        self.assertEqual(result.vendor_code, "EZETAP_1000003")
        self.assertTrue(result.message.startswith("Card Declined."))
        self.assertEqual(result.auth_code, "")
        self.assertNotIn("rrn", result.details)
        self.assertNotIn("auth_code", result.details)

    def test_expired(self):
        for body in (
            doc_authorized_body(REFERENCE, status="EXPIRED"),
            {**LIVE_STATUS_WAITING, "messageCode": "P2P_STATUS_IN_EXPIRED"},
        ):
            with self.subTest(body=body.get("status") or body["messageCode"]):
                self.assertEqual(self.status_of(body).state, ezetap.EXPIRED)

    def test_anything_unrecognised_is_still_pending(self):
        for overrides in (
            {"status": "PENDING"},
            {"status": "TC_PENDING"},
            {"status": "REFUND_PENDING"},
            {"status": "SOMETHING_NEW"},
            {"messageCode": "P2P_SOMETHING_NEW", "realCode": "P2P_SOMETHING_NEW"},
            {"messageCode": "P2P_DEVICE_TXN_DONE"},
            {"messageCode": "P2P_STATUS_UNKNOWN"},
            {"errorCode": "EZETAP_1000003"},
        ):
            with self.subTest(overrides=overrides):
                result = self.status_of({**LIVE_STATUS_WAITING, **overrides})
                self.assertEqual(result.state, ezetap.PENDING)

    def test_vendor_stages(self):
        for message_code, stage in (
            ("P2P_STATUS_QUEUED", "queued"),
            ("P2P_DEVICE_SENT", "sent"),
            ("P2P_DEVICE_RECEIVED", "received"),
            ("P2P_DEVICE_TXN_DONE", "done"),
            ("P2P_STATUS_UNKNOWN", None),
            ("", None),
        ):
            with self.subTest(message_code=message_code):
                self.assertEqual(ezetap.vendor_stage(message_code), stage)
        self.assertEqual(ezetap.vendor_stage("p2p_device_sent"), "sent")

    def test_errors_are_no_answer(self):
        for body, error in (
            (LIVE_AUTH_FAILED, "credentials_rejected"),
            (LIVE_STATUS_REQUEST_MISSING, "vendor_rejected"),
            ({"success": False}, "vendor_rejected"),
        ):
            with self.subTest(body=body):
                result = self.status_of(body)
                self.assertFalse(result.ok)
                self.assertEqual((result.state, result.error), (ezetap.ERROR, error))


class TestVendorAmounts(GatewayTestBase):
    def paid_amount(self, **overrides):
        return self.status_of(doc_authorized_body(REFERENCE, **overrides)).amount

    def test_amount_formats(self):
        for value, expected in (
            (1.0, Decimal("1.00")),
            (531, Decimal("531.00")),
            ("450.5", Decimal("450.50")),
            (450.505, Decimal("450.51")),
        ):
            with self.subTest(value=value):
                self.assertEqual(self.paid_amount(amount=value), expected)

    def test_float_is_read_exactly(self):
        self.vendor_answers(
            vendor_response(
                b'{"success": true, "status": "AUTHORIZED", "amount": 0.1, '
                b'"p2pRequestId": "' + FAKE_REQUEST_ID.encode() + b'"}'
            )
        )

        self.assertEqual(self.status().amount, Decimal("0.10"))

    def test_missing_zero_or_unreadable_amount_is_none(self):
        for overrides in (
            {"amount": 0, "amountOriginal": 0},
            {"amount": None, "amountOriginal": None},
            {"amount": "", "amountOriginal": ""},
            {"amount": "abc", "amountOriginal": "NaN"},
            {"amount": -5, "amountOriginal": True},
        ):
            with self.subTest(overrides=overrides):
                self.assertIsNone(self.paid_amount(**overrides))

    def test_original_amount_when_amount_is_blank(self):
        self.assertEqual(
            self.paid_amount(amount=0, amountOriginal=99.5), Decimal("99.50")
        )

    def test_tip_cashback_and_currency(self):
        result = self.status_of(
            doc_authorized_body(
                REFERENCE, amountAdditional=10, amountCashBack=5.5, currencyCode="aed"
            )
        )

        self.assertEqual(result.tip_amount, Decimal("10.00"))
        self.assertEqual(result.cashback_amount, Decimal("5.50"))
        self.assertEqual(result.currency, "AED")

    def test_payment_mode_falls_back_to_a_specific_requested_mode(self):
        for overrides, mode in (
            ({"paymentMode": None, "mode": "UPI"}, "UPI"),
            ({"paymentMode": None, "mode": "ALL"}, ""),
            ({"paymentMode": "cash", "mode": "ALL"}, "CASH"),
        ):
            with self.subTest(overrides=overrides):
                result = self.status_of(doc_authorized_body(REFERENCE, **overrides))
                self.assertEqual(result.payment_mode, mode)

    def test_paid_at_needs_an_offset(self):
        for value, expected in (
            ("2026-12-08T13:40:29+05:30", datetime(2026, 12, 8, 8, 10, 29, tzinfo=UTC)),
            ("2026-12-08T13:40:29", None),
            ("08/12/2026 13:40:29", None),
            ("", None),
        ):
            with self.subTest(value=value):
                result = self.status_of(
                    doc_authorized_body(REFERENCE, chargeSlipDate=value)
                )
                self.assertEqual(result.paid_at, expected)

    def test_card_last4_keeps_digits_only(self):
        result = self.status_of(
            doc_authorized_body(REFERENCE, cardLastFourDigit="XXXX-1234")
        )

        self.assertEqual(result.details["card_last4"], "1234")


class TestSensitiveFields(GatewayTestBase):
    def test_nothing_outside_the_whitelist_is_kept(self):
        result = self.status_of(doc_authorized_body(REFERENCE))

        self.assertLessEqual(set(result.details), set(ezetap.DETAIL_KEYS))
        kept = repr(result)
        for key, value in SENSITIVE_VALUES.items():
            with self.subTest(key=key):
                self.assertNotIn(value, kept)

    def test_receipt_urls_are_never_kept(self):
        self.assertNotIn("receipt_url", ezetap.DETAIL_KEYS)
        self.assertNotIn(
            "receipt", repr(self.status_of(doc_authorized_body(REFERENCE)))
        )


class TestCancelResults(GatewayTestBase):
    def test_accepted(self):
        self.vendor_answers(LIVE_CANCEL_ACCEPTED)

        result = self.cancel()

        self.assertTrue(result.ok)
        self.assertEqual(result.state, ezetap.PENDING)

    def test_duplicate_or_already_skipped_counts_as_accepted(self):
        for body in (
            LIVE_CANCEL_DUPLICATE,
            {"success": False, "errorCode": "EZETAP_0000609"},
        ):
            with self.subTest(code=body["errorCode"]):
                self.vendor_answers(body)
                result = self.cancel()
                self.assertTrue(result.ok)
                self.assertEqual(result.vendor_code, body["errorCode"])

    def test_unknown_request_changes_nothing(self):
        self.vendor_answers(LIVE_CANCEL_NOT_FOUND)

        result = self.cancel()

        self.assertFalse(result.ok)
        self.assertEqual(result.state, ezetap.NOT_FOUND)

    def test_payment_already_started(self):
        for body in (
            {"success": False, "errorCode": "P2P_PAYMENT_INITIATED"},
            {
                "success": False,
                "errorCode": "EZETAP_0000999",
                "realCode": "P2P_PAYMENT_INITIATED",
            },
            {"success": True, "messageCode": "P2P_PAYMENT_INITIATED"},
        ):
            with self.subTest(body=body):
                self.vendor_answers(body)
                result = self.cancel()
                self.assertFalse(result.ok)
                self.assertEqual(result.error, ezetap.PAYMENT_IN_PROGRESS)

    def test_refused(self):
        self.vendor_answers(LIVE_AUTH_FAILED)

        result = self.cancel()

        self.assertFalse(result.ok)
        self.assertEqual(
            (result.state, result.error), (ezetap.ERROR, "credentials_rejected")
        )

    def test_answer_about_another_request(self):
        self.vendor_answers(
            {**LIVE_CANCEL_ACCEPTED, "p2pRequestId": "261208000000000E010009999"}
        )

        result = self.cancel()

        self.assertFalse(result.ok)
        self.assertEqual(result.state, ezetap.MISMATCH)


class TestTransport(GatewayTestBase):
    def unreachable(self, answer, call=None) -> POSUnreachable:
        self.vendor_answers(answer)
        with self.assertRaises(POSUnreachable) as caught:
            (call or self.push)()
        return caught.exception

    def test_never_sent(self):
        for answer in (
            requests.ConnectTimeout("connect timed out"),
            _refused(),
            _unresolved(),
            requests.exceptions.MissingSchema("no scheme"),
            requests.exceptions.InvalidURL("bad url"),
            vendor_response(b"", 302, {"Location": "https://elsewhere.invalid/"}),
            vendor_response(b"", 301),
        ):
            with self.subTest(answer=type(answer).__name__):
                error = self.unreachable(answer)
                self.assertFalse(error.sent)
                self.assertEqual(error.operation, "pay")

    def test_maybe_sent(self):
        for answer in (
            requests.ReadTimeout("read timed out"),
            _reset_after_send(),
            requests.exceptions.ChunkedEncodingError("broken"),
            requests.exceptions.SSLError(
                MaxRetryError(None, "/", Urllib3SSLError("bad handshake"))
            ),
            requests.exceptions.ProxyError("proxy"),
            requests.ConnectionError("unknown"),
            RuntimeError("anything else"),
            vendor_response(b"<html>oops</html>", 500),
            vendor_response(b"", 502),
            vendor_response(LIVE_PAY_ACCEPTED, 503),
            vendor_response(b"<html>not json</html>", 200),
            vendor_response([1, 2], 200),
            vendor_response(LIVE_PAY_ACCEPTED, 404),
            vendor_response(b"", 404),
            vendor_response(b"", 101),
        ):
            with self.subTest(
                answer=getattr(answer, "status_code", type(answer).__name__)
            ):
                self.assertTrue(self.unreachable(answer).sent)

    def test_status_and_cancel_raise_the_same_way(self):
        self.assertFalse(self.unreachable(_refused(), self.status).sent)
        self.assertEqual(self.unreachable(_refused(), self.status).operation, "status")
        self.assertTrue(self.unreachable(requests.ReadTimeout(), self.cancel).sent)

    def test_error_keeps_no_link_to_the_original_exception(self):
        for answer in (_refused(), requests.ReadTimeout(), vendor_response(b"", 500)):
            with self.subTest(answer=type(answer).__name__):
                error = self.unreachable(answer)
                self.assertIsNone(error.__cause__)
                self.assertIsNone(error.__context__)

    def test_unexpected_failure_while_reading_an_answer(self):
        self.vendor_answers(LIVE_STATUS_WAITING)
        with (
            patch.object(ezetap, "_status_result", side_effect=KeyError("boom")),
            self.assertRaises(POSUnreachable) as caught,
        ):
            self.status()

        self.assertTrue(caught.exception.sent)
        self.assertEqual(caught.exception.reason, "KeyError")
        self.assertIsNone(caught.exception.__context__)


class TestSecrets(GatewayTestBase):
    SCENARIOS = (
        ("push", "accepted", LIVE_PAY_ACCEPTED),
        ("push", "device busy", LIVE_PAY_DEVICE_BUSY),
        ("push", "auth failed", LIVE_AUTH_FAILED),
        ("push", "read timeout", requests.ReadTimeout("read timed out")),
        ("push", "refused", _refused()),
        ("status", "waiting", LIVE_STATUS_WAITING),
        ("status", "not found", LIVE_STATUS_NOT_FOUND),
        ("status", "paid", doc_authorized_body(REFERENCE)),
        ("status", "server error", vendor_response(b"oops", 500)),
        ("cancel", "accepted", LIVE_CANCEL_ACCEPTED),
        ("cancel", "duplicate", LIVE_CANCEL_DUPLICATE),
    )

    def test_key_username_and_session_never_reach_the_logs(self):
        for operation, label, answer in self.SCENARIOS:
            with self.subTest(operation=operation, answer=label):
                self.vendor_answers(answer)
                with self.assertLogs(LOGGER, level=logging.DEBUG) as logs:
                    try:
                        getattr(self, operation)()
                    except POSUnreachable as error:
                        logs.output.append(f"{error!r} {error}")
                text = "\n".join(logs.output)
                for secret in (FAKE_API_KEY, FAKE_USERNAME, FAKE_SESSION_KEY):
                    self.assertNotIn(secret, text)

    def test_the_answer_log_names_the_abstract_status(self):
        with self.assertLogs(LOGGER, logging.DEBUG) as logs:
            self.status_of(LIVE_STATUS_WAITING)

        self.assertIn("abstract_status=PROCESSING", logs.output[-1])

    def test_credentials_repr_hides_the_key(self):
        for text in (repr(CREDS), str(CREDS), f"{CREDS}"):
            self.assertNotIn(FAKE_API_KEY, text)
            self.assertNotIn(FAKE_USERNAME, text)
        self.assertEqual(repr(CREDS), "POSCredentials(source='deployment')")


class TestReconciliationMethod(SimpleTestCase):
    def test_method_table(self):
        for payment_mode, card_type, method in (
            ("CARD", "CREDIT", "ccca"),
            ("CARD", "DEBIT", "debc"),
            ("CARD", "", "debc"),
            ("", "CREDIT", "ccca"),
            ("UPI", "", "ddpo"),
            ("BHARATQR", "", "ddpo"),
            ("CASH", "", "cash"),
            ("CHEQUE", "", "chck"),
            ("upi", "", "ddpo"),
            ("AMAZONPAY", "", "debc"),
            ("", "", "debc"),
        ):
            with self.subTest(payment_mode=payment_mode, card_type=card_type):
                self.assertEqual(
                    ezetap.reconciliation_method(payment_mode, card_type), method
                )


class TestPosSettings(PosSettingsMixin, SimpleTestCase):
    def test_no_pos_setting_is_required(self):
        self.assertFalse(
            [name for name in REQUIRED_SETTINGS if name.startswith("RAZORPAY_POS_")]
        )

    def test_defaults_are_typed(self):
        expected = {
            "RAZORPAY_POS_BASE_URL": "",
            "RAZORPAY_POS_USERNAME": "",
            "RAZORPAY_POS_APP_KEY": "",
            "RAZORPAY_POS_ORG_CODE": "",
            "RAZORPAY_POS_CANCEL_PATH": "/api/3.0/p2padapter/cancel",
            "RAZORPAY_POS_REQUEST_TIMEOUT": 8,
            "RAZORPAY_POS_POLLING_ENABLED": True,
            "RAZORPAY_POS_POLL_INTERVAL": 10,
            "RAZORPAY_POS_STATUS_MIN_INTERVAL": 5,
            "RAZORPAY_POS_PAYMENT_TIMEOUT": 150,
            "RAZORPAY_POS_NOT_FOUND_GRACE": 30,
            "RAZORPAY_POS_HOLD_HARD_CAP": 600,
            "RAZORPAY_POS_WATCH_GRACE": 900,
            "RAZORPAY_POS_WATCH_HARD_CAP": 86400,
        }
        pos_defaults = {
            name: value
            for name, value in DEFAULTS.items()
            if name.startswith("RAZORPAY_POS_")
        }
        self.assertEqual(pos_defaults, expected)
        for name, value in expected.items():
            self.assertIs(type(DEFAULTS[name]), type(value), name)

    def test_the_environment_cannot_configure_pos_in_tests(self):
        self.assertEqual(settings.RAZORPAY_POS_BASE_URL, "")
        self.assertEqual(settings.RAZORPAY_POS_APP_KEY, "")
        self.assertFalse(pos_credentials.deployment_configured())

    def test_configured_only_with_host_username_and_key(self):
        self.configure_pos()
        self.assertTrue(pos_credentials.deployment_configured())
        self.pos_settings(RAZORPAY_POS_APP_KEY="")
        self.assertFalse(pos_credentials.deployment_configured())
