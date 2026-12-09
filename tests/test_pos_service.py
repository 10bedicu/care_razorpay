"""The POS service: create, the state machine, settlement and the poller.

The vendor is mocked, either at the client (``ezetap.push/status/cancel``) or,
where the live sandbox answers matter, at the HTTP layer with those bodies.
"""

import itertools
import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock, patch

import requests
from care_razorpay.models import (
    RazorpayCapturedPayment,
    RazorpayPOSConfig,
    RazorpayPOSPayment,
    RazorpayPOSTerminal,
)
from care_razorpay.reconciliation import record_payment as real_record_payment
from care_razorpay.utils import ezetap
from django.core.cache import cache
from django.db import OperationalError
from model_bakery import baker

from care.emr.locks.billing import InvoiceLock
from care.emr.models.payment_reconciliation import PaymentReconciliation
from care.utils.lock import Lock, ObjectLocked
from care.utils.time_util import care_now
from care_razorpay import pos, tasks
from tests.pos_base import (
    FAKE_API_KEY,
    FAKE_BASE_URL,
    FAKE_REQUEST_ID,
    FAKE_TXN_ID,
    LIVE_AUTH_FAILED,
    LIVE_CANCEL_ACCEPTED,
    LIVE_CANCEL_DUPLICATE,
    LIVE_CANCEL_NOT_FOUND,
    LIVE_PAY_ACCEPTED,
    LIVE_PAY_DEVICE_BUSY,
    LIVE_PAY_DEVICE_NOT_FOUND,
    LIVE_PAY_MODE_NOT_FOUND,
    LIVE_STATUS_CANCELLED,
    LIVE_STATUS_NOT_FOUND,
    LIVE_STATUS_WAITING,
    SENSITIVE_VALUES,
    PosTestBase,
    doc_authorized_body,
    doc_declined_body,
    result,
)

Status = RazorpayPOSPayment.Status
IST = timezone(timedelta(hours=5, minutes=30))
PAID_AT = datetime(2026, 12, 8, 13, 40, 29, tzinfo=IST)
TXN_DETAILS = {
    "txn_id": FAKE_TXN_ID,
    "rrn": "RR0000001",
    "auth_code": "AUTH01",
    "payment_mode": "CARD",
    "card_brand": "VISA",
    "card_type": "CREDIT",
    "card_last4": "4242",
    "tid": "TID00001",
    "mid": "MID000000001",
    "paid_at": PAID_AT.isoformat(),
}
DETAILS = {**TXN_DETAILS, "abstract_status": "AUTHORIZED"}
CLOSE_ENOUGH = timedelta(seconds=10)

_request_ids = itertools.count(1)
_txn_ids = itertools.count(1)


def new_request_id() -> str:
    return f"261208000000000E1{next(_request_ids):08d}"


def new_txn_id() -> str:
    return f"261208000000000E3{next(_txn_ids):08d}"


def ago(seconds: float) -> datetime:
    return care_now() - timedelta(seconds=seconds)


def later(seconds: float) -> datetime:
    return care_now() + timedelta(seconds=seconds)


def pending(**fields):
    return result(ezetap.PENDING, ok=True, **fields)


def accepted(request_id=None):
    return result(ezetap.PENDING, ok=True, request_id=request_id or new_request_id())


class ServiceTestBase(PosTestBase):
    def setUp(self):
        super().setUp()
        self.configure_pos()
        self.invoice = self.make_invoice("INV-SVC", Decimal(100))
        self.terminal = self.make_terminal()
        self.rebalance = self.start(patch.object(pos, "rebalance_account_task"))

    def start(self, patcher):
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def vendor(self, operation: str, *answers, **kwargs) -> Mock:
        """Patch one client call: each answer is returned, or raised, in turn."""
        if answers:
            kwargs["side_effect"] = list(answers)
        return self.start(patch.object(ezetap, operation, **kwargs))

    def silent_vendor(self) -> dict:
        """Every client call fails the test."""
        return {
            name: self.vendor(name, side_effect=AssertionError(f"{name} called"))
            for name in ("push", "status", "cancel")
        }

    def pushed(self, invoice=None, terminal=None, **fields) -> RazorpayPOSPayment:
        fields.setdefault("status", Status.PUSHED)
        fields.setdefault("p2p_request_id", new_request_id())
        fields.setdefault("pushed_at", care_now())
        return self.make_pos_payment(
            invoice or self.invoice, terminal or self.terminal, **fields
        )

    def closed(self, status=Status.CANCELLED, **fields) -> RazorpayPOSPayment:
        fields.setdefault("watch_until", later(600))
        fields.setdefault("closed_at", care_now())
        return self.pushed(status=status, **fields)

    def paid_row(self, invoice=None, txn_id=None, **fields) -> RazorpayPOSPayment:
        invoice = invoice or self.make_invoice(f"INV-PAID-{next(_txn_ids)}")
        txn_id = txn_id or new_txn_id()
        return self.pushed(
            invoice=invoice,
            terminal=self.make_terminal(),
            status=Status.PAID,
            txn_id=txn_id,
            reconciliation=self.make_reconciliation(invoice, reference=txn_id),
            **fields,
        )

    def paid(self, row, **fields) -> ezetap.POSResult:
        answer = {
            "txn_id": FAKE_TXN_ID,
            "amount": row.amount,
            "message_code": "P2P_DEVICE_TXN_DONE",
            "txn_status": "AUTHORIZED",
            "request_id": row.p2p_request_id,
            "reference": row.reference,
            "currency": "INR",
            "payment_mode": "CARD",
            "card_type": "CREDIT",
            "auth_code": "AUTH01",
            "paid_at": PAID_AT,
            "details": DETAILS,
            **fields,
        }
        return result(ezetap.PAID, **answer)

    def refresh(self, row, source=pos.HTTP) -> RazorpayPOSPayment:
        return pos.refresh(row.pk, source=source)

    def ask_again(self, row) -> None:
        """Let the next refresh call the vendor, as STATUS_MIN_INTERVAL would."""
        cache.delete(pos.status_key(row))

    def reload(self, row) -> RazorpayPOSPayment:
        row.refresh_from_db()
        return row

    def reconciliations(self, invoice=None):
        return PaymentReconciliation.objects.filter(
            target_invoice=invoice or self.invoice
        )

    def assert_soon(self, value, expected_from_now: float):
        self.assertAlmostEqual(value, later(expected_from_now), delta=CLOSE_ENOUGH)


# --- create ------------------------------------------------------------------


class TestCreate(ServiceTestBase):
    def draft_invoice(self):
        invoice = self.make_invoice("INV-DRAFT")
        type(invoice).objects.filter(pk=invoice.pk).update(status="draft")
        invoice.refresh_from_db()
        return invoice

    def create(self, invoice=None, terminal=None, amount=None, mode=None):
        return pos.create(
            self.user, invoice or self.invoice, terminal or self.terminal, amount, mode
        )

    def refused(self, code, status_code=400, **kwargs) -> pos.POSError:
        with self.assertRaises(pos.POSError) as caught:
            self.create(**kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(caught.exception.status_code, status_code)
        return caught.exception

    def test_the_row_is_saved_before_the_vendor_is_called(self):
        seen = {}

        def push(creds, **sent):
            seen["rows"] = list(RazorpayPOSPayment.objects.values("status", "amount"))
            seen["sent"] = sent
            return accepted("REQ-FIRST")

        self.vendor("push", side_effect=push)

        row = self.create(amount="40")

        self.assertEqual(
            seen["rows"], [{"status": Status.INITIATING, "amount": Decimal("40.00")}]
        )
        self.assertEqual(
            seen["sent"],
            {
                "device_id": self.terminal.device_id,
                "amount": Decimal("40.00"),
                "reference": row.reference,
                "invoice_number": "INV-SVC",
                "mode": "ALL",
                "account_label": "",
            },
        )
        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(row.p2p_request_id, "REQ-FIRST")
        self.assertEqual(row.created_by, self.user)

    def test_an_accepted_push_is_followed(self):
        self.vendor_answers(LIVE_PAY_ACCEPTED)

        row = self.create()

        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(row.p2p_request_id, FAKE_REQUEST_ID)
        self.assertAlmostEqual(row.pushed_at, care_now(), delta=CLOSE_ENOUGH)
        self.assertEqual(row.error_code, "")
        self.assertFalse(row.needs_review)
        self.assertTrue(pos.pollable(row))
        body = self.sent_body()
        self.assertEqual(body["externalRefNumber"], row.reference)
        self.assertEqual(body["externalRefNumber2"], "INV-SVC")
        self.assertEqual(body["amount"], "100.00")
        self.assertEqual(body["pushTo"], {"deviceId": self.terminal.device_id})

    def test_a_vendor_refusal_fails_the_row_with_nothing_held(self):
        refusals = (
            (LIVE_PAY_DEVICE_BUSY, "terminal_busy_at_vendor"),
            (LIVE_PAY_DEVICE_NOT_FOUND, "terminal_not_registered"),
            (LIVE_PAY_MODE_NOT_FOUND, "mode_not_enabled"),
            (LIVE_AUTH_FAILED, "credentials_rejected"),
        )
        for body, code in refusals:
            with self.subTest(code):
                self.vendor_answers(body)

                error = self.refused(code, 422)

                row = error.payment
                self.assertEqual(row.status, Status.FAILED)
                self.assertEqual(row.error_code, code)
                self.assertEqual(row.vendor_error_code, body["errorCode"])
                self.assertEqual(row.error_message, body["errorMessage"])
                self.assertIsNotNone(row.closed_at)
                self.assertIsNone(row.watch_until)
                self.assertFalse(row.needs_review)
                self.assertFalse(pos.pollable(row))
        # nothing was left holding the terminal or the invoice
        self.assertIsNone(pos.active_payment(self.invoice))

    def test_a_push_that_never_left_is_503(self):
        self.vendor_answers(requests.ConnectTimeout())

        error = self.refused(pos.VENDOR_UNREACHABLE, 503)

        self.assertEqual(error.payment.status, Status.FAILED)
        self.assertFalse(error.payment.needs_review)
        self.assertFalse(pos.vendor_reachable())

    def test_a_push_that_may_have_landed_is_held_for_review(self):
        self.vendor_answers(requests.ReadTimeout())

        with self.assertLogs("care_razorpay.pos", "ERROR") as logs:
            row = self.create()

        self.assertEqual(row.status, Status.UNKNOWN)
        self.assertEqual(row.error_code, pos.PUSH_UNCONFIRMED)
        self.assertEqual(row.p2p_request_id, "")
        self.assertTrue(row.needs_review)
        self.assertEqual(row.review_reason, pos.PUSH_UNCONFIRMED)
        self.assertIn(str(row.external_id), logs.output[0])
        self.assertEqual(pos.active_payment(self.invoice), row)

    def test_an_unconfirmed_push_with_an_id_can_be_followed(self):
        self.vendor(
            "push",
            result(
                ezetap.ERROR,
                ok=False,
                error=ezetap.PUSH_UNCONFIRMED,
                request_id="REQ-HALF",
            ),
        )

        row = self.create()

        self.assertEqual(row.status, Status.UNKNOWN)
        self.assertEqual(row.p2p_request_id, "REQ-HALF")
        self.assertIsNotNone(row.pushed_at)
        self.assertTrue(pos.pollable(row))
        self.assertTrue(pos.can_cancel(row))

    def test_a_zero_or_unreadable_amount_is_refused(self):
        push = self.vendor("push", side_effect=AssertionError("pushed"))
        for amount in ("0", "0.00", Decimal(0), "-5", "abc", "NaN", "Infinity", "1e40"):
            with self.subTest(amount=amount):
                error = self.refused(pos.AMOUNT_INVALID, amount=amount)
                self.assertEqual(error.field, "amount")
        self.assertFalse(RazorpayPOSPayment.objects.exists())
        push.assert_not_called()

    def test_more_than_two_decimals_is_refused(self):
        self.refused(pos.AMOUNT_INVALID, amount="10.005")

    def test_trailing_zero_decimals_are_accepted(self):
        self.vendor("push", accepted())
        invoice = self.make_invoice("INV-500", Decimal(500))

        row = self.create(invoice=invoice, amount="450.000")

        self.assertEqual(row.amount, Decimal("450.00"))

    def test_no_amount_means_the_outstanding_floored_to_cents(self):
        self.make_reconciliation(self.invoice, Decimal(30))
        self.vendor("push", accepted(), accepted())

        self.assertEqual(self.create().amount, Decimal("70.00"))
        self.assertEqual(pos.default_amount(self.invoice), Decimal("70.00"))

        RazorpayPOSPayment.objects.update(status=Status.CANCELLED)
        with patch.object(pos, "invoice_outstanding", return_value=Decimal("99.999")):
            self.assertEqual(self.create().amount, Decimal("99.99"))

    def test_more_than_the_outstanding_is_refused(self):
        error = self.refused(pos.AMOUNT_EXCEEDS_OUTSTANDING, amount="100.01")

        self.assertEqual(error.field, "amount")
        self.assertIn("100.00", str(error.detail))

    def test_refusals_before_anything_is_written(self):
        push = self.vendor("push", side_effect=AssertionError("pushed"))
        other_facility = self.create_facility(self.user)
        soundbox = self.make_terminal(terminal_type=RazorpayPOSTerminal.Type.SOUNDBOX)
        settled = self.make_invoice("INV-SETTLED", Decimal(100))
        self.make_reconciliation(settled, Decimal(100))
        cases = (
            (
                pos.TERMINAL_INACTIVE,
                400,
                {"terminal": self.make_terminal(is_active=False)},
            ),
            (
                pos.TERMINAL_NOT_FOUND,
                404,
                {"terminal": self.make_terminal(facility=other_facility)},
            ),
            (pos.MODE_NOT_SUPPORTED, 400, {"mode": "CASH"}),
            (pos.MODE_NOT_SUPPORTED, 400, {"terminal": soundbox, "mode": "CARD"}),
            (
                pos.INVOICE_NOT_COLLECTIBLE,
                400,
                {"invoice": self.draft_invoice()},
            ),
            (
                pos.INVOICE_NOT_COLLECTIBLE,
                400,
                {"invoice": self.make_invoice("INV-REFUND", is_refund=True)},
            ),
            (pos.INVOICE_NOT_COLLECTIBLE, 400, {"invoice": settled}),
        )
        for code, status_code, kwargs in cases:
            with self.subTest(
                code, **{key: str(value) for key, value in kwargs.items()}
            ):
                self.refused(code, status_code, **kwargs)
        self.pos_settings(RAZORPAY_POS_BASE_URL="")
        self.refused(pos.POS_NOT_CONFIGURED)

        self.assertFalse(RazorpayPOSPayment.objects.exists())
        push.assert_not_called()

    def test_a_soundbox_takes_upi(self):
        push = self.vendor("push", accepted())
        soundbox = self.make_terminal(terminal_type=RazorpayPOSTerminal.Type.SOUNDBOX)

        row = self.create(terminal=soundbox)

        self.assertEqual(row.mode, "UPI")
        self.assertEqual(push.call_args.kwargs["device_id"], soundbox.device_id)

    def test_a_busy_terminal_names_the_invoice_it_is_in_use_for(self):
        push = self.vendor("push", side_effect=AssertionError("pushed"))
        blocker = self.pushed(invoice=self.make_invoice("INV-BLOCK"))

        error = self.refused(pos.TERMINAL_BUSY, 409)

        self.assertEqual(error.payment, blocker)
        self.assertEqual(error.field, "terminal")
        self.assertIn("INV-BLOCK", str(error.detail))
        self.assertEqual(RazorpayPOSPayment.objects.count(), 1)
        push.assert_not_called()

    def test_an_invoice_with_a_payment_in_progress_is_busy(self):
        blocker = self.pushed(terminal=self.make_terminal())

        error = self.refused(pos.INVOICE_BUSY, 409)

        self.assertEqual(error.payment, blocker)
        self.assertEqual(RazorpayPOSPayment.objects.count(), 1)

    def test_an_unrecorded_payment_blocks_the_invoice(self):
        unrecorded = self.closed(
            status=Status.FAILED,
            error_code=pos.SETTLEMENT_FAILED,
            txn_id=FAKE_TXN_ID,
            watch_until=None,
        )

        error = self.refused(pos.UNRECORDED_PAYMENT, 409)

        self.assertEqual(error.payment, unrecorded)
        self.assertEqual(pos.blocked_code(self.invoice), pos.UNRECORDED_PAYMENT)

    def test_a_locked_invoice_is_423(self):
        with InvoiceLock(self.invoice), self.assertRaises(ObjectLocked):
            self.create()

        self.assertFalse(RazorpayPOSPayment.objects.exists())

    def test_an_open_scan_and_pay_order_is_refused(self):
        message = "Invoice has an active payment link and cannot be changed."
        with patch.object(
            pos.abdm_compat, "scan_pay_blocked_message", return_value=message
        ):
            error = self.refused(pos.ABDM_ORDER_OPEN, 409)

        self.assertEqual(str(error.detail), message)
        self.assertFalse(RazorpayPOSPayment.objects.exists())

    def test_the_facility_credentials_are_used_when_it_has_them(self):
        RazorpayPOSConfig.objects.create(
            facility=self.facility,
            username=" facility-user ",
            api_key="fake-facility-key",
            org_code="FAKEORG",
        )
        self.vendor_answers(LIVE_PAY_ACCEPTED)

        self.create()

        body = self.sent_body()
        self.assertEqual(body["username"], "facility-user")
        self.assertEqual(body["appKey"], "fake-facility-key")
        self.assertEqual(body["orgCode"], "FAKEORG")

    def test_a_removed_override_falls_back_to_the_deployment(self):
        RazorpayPOSConfig.objects.create(
            facility=self.facility, username="gone", api_key="fake-gone-key"
        )
        RazorpayPOSConfig.objects.update(deleted=True)
        self.vendor_answers(LIVE_PAY_ACCEPTED)

        self.create()

        self.assertEqual(self.sent_body()["appKey"], FAKE_API_KEY)

    def test_an_incomplete_override_is_not_configured(self):
        RazorpayPOSConfig.objects.create(
            facility=self.facility, username="half", api_key=""
        )

        self.refused(pos.POS_NOT_CONFIGURED)


class TestPushAnswer(ServiceTestBase):
    """What arrives for a row the clock already moved on."""

    def test_a_late_id_makes_an_unconfirmed_row_followable(self):
        row = self.make_pos_payment(
            self.invoice,
            self.terminal,
            status=Status.UNKNOWN,
            error_code=pos.PUSH_UNCONFIRMED,
            needs_review=True,
            review_reason=pos.PUSH_UNCONFIRMED,
        )

        row = pos._record_push(row.pk, accepted("REQ-LATE"))  # noqa: SLF001

        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(row.p2p_request_id, "REQ-LATE")
        self.assertIsNotNone(row.pushed_at)
        self.assertEqual(row.error_code, "")
        # once flagged, a person decides
        self.assertTrue(row.needs_review)

    def test_a_late_refusal_fails_an_unconfirmed_row(self):
        row = self.make_pos_payment(self.invoice, self.terminal, status=Status.UNKNOWN)

        row = pos._record_push(  # noqa: SLF001
            row.pk,
            result(ezetap.FAILED, ok=False, error="terminal_offline"),
        )

        self.assertEqual(row.status, Status.FAILED)
        self.assertEqual(row.error_code, "terminal_offline")

    def test_an_id_after_expiry_is_watched_for_a_payment(self):
        row = self.make_pos_payment(
            self.invoice,
            self.terminal,
            status=Status.EXPIRED,
            error_code=pos.PUSH_UNCONFIRMED,
        )

        with self.assertLogs("care_razorpay.pos", "WARNING"):
            row = pos._record_push(row.pk, accepted("REQ-AFTER"))  # noqa: SLF001

        self.assertEqual(row.status, Status.EXPIRED)
        self.assertEqual(row.p2p_request_id, "REQ-AFTER")
        self.assert_soon(row.watch_until, 86400)
        self.assertTrue(pos.pollable(row))

    def test_an_answer_that_cannot_be_saved_leaves_the_row_to_the_clock(self):
        row = self.make_pos_payment(self.invoice, self.terminal)

        with (
            patch.object(
                pos, "locked_pos_payment", side_effect=OperationalError("db down")
            ) as locked,
            patch.object(pos.time, "sleep"),
            self.assertLogs("care_razorpay.pos", "ERROR") as logs,
        ):
            pos._record_push(row.pk, accepted("REQ-LOST"))  # noqa: SLF001

        self.assertEqual(locked.call_count, pos.PUSH_RECORD_ATTEMPTS)
        self.assertIn("REQ-LOST", logs.output[0])
        self.assertEqual(self.reload(row).status, Status.INITIATING)
        RazorpayPOSPayment.objects.update(created_date=ago(61))
        pos.advance_clock()
        self.assertEqual(self.reload(row).status, Status.UNKNOWN)


# --- the clock ---------------------------------------------------------------


class TestAdvanceClock(ServiceTestBase):
    def test_a_quiet_push_becomes_unconfirmed(self):
        stale = self.make_pos_payment(self.invoice, self.terminal)
        fresh = self.make_pos_payment(self.make_invoice("INV-FRESH"))
        RazorpayPOSPayment.objects.filter(pk=stale.pk).update(created_date=ago(61))

        with self.assertLogs("care_razorpay.pos", "ERROR") as logs:
            self.assertEqual(pos.advance_clock(), 1)

        stale = self.reload(stale)
        self.assertEqual(stale.status, Status.UNKNOWN)
        self.assertEqual(stale.error_code, pos.PUSH_UNCONFIRMED)
        self.assertEqual(stale.review_reason, pos.PUSH_UNCONFIRMED)
        self.assertIn(pos.PUSH_UNCONFIRMED, logs.output[0])
        self.assertEqual(self.reload(fresh).status, Status.INITIATING)

    def test_an_unconfirmed_push_without_an_id_expires_at_the_timeout(self):
        due = self.make_pos_payment(
            self.invoice,
            self.terminal,
            status=Status.UNKNOWN,
            error_code=pos.PUSH_UNCONFIRMED,
            needs_review=True,
            review_reason=pos.PUSH_UNCONFIRMED,
        )
        waiting = self.make_pos_payment(
            self.make_invoice("INV-WAIT"), status=Status.UNKNOWN
        )
        RazorpayPOSPayment.objects.filter(pk=due.pk).update(created_date=ago(151))
        RazorpayPOSPayment.objects.filter(pk=waiting.pk).update(created_date=ago(140))

        pos.advance_clock()

        due = self.reload(due)
        self.assertEqual(due.status, Status.EXPIRED)
        self.assertEqual(due.error_code, pos.PUSH_UNCONFIRMED)
        self.assertIsNotNone(due.closed_at)
        # nothing to ask about without an id
        self.assertIsNone(due.watch_until)
        self.assertEqual(due.review_reason, pos.PUSH_UNCONFIRMED)
        self.assertEqual(self.reload(waiting).status, Status.UNKNOWN)

    def test_a_held_row_expires_at_the_hard_cap_and_is_watched(self):
        for status in (Status.PUSHED, Status.CANCEL_REQUESTED, Status.UNKNOWN):
            with self.subTest(status):
                row = self.pushed(
                    invoice=self.make_invoice(f"INV-CAP-{status}"),
                    terminal=self.make_terminal(),
                    status=status,
                    pushed_at=ago(601),
                )

                with self.assertLogs("care_razorpay.pos", "ERROR"):
                    pos.advance_clock()

                row = self.reload(row)
                self.assertEqual(row.status, Status.EXPIRED)
                self.assertEqual(row.error_code, pos.EXPIRED_UNCONFIRMED)
                self.assertIn(pos.EXPIRED_UNCONFIRMED, row.review_reason)
                self.assert_soon(row.watch_until, 86400)
                self.assertTrue(pos.pollable(row))

    def test_the_hard_cap_keeps_a_recording_failure_visible(self):
        row = self.pushed(pushed_at=ago(601), error_code=pos.SETTLEMENT_FAILED)

        pos.advance_clock()

        row = self.reload(row)
        self.assertEqual(row.status, Status.EXPIRED)
        self.assertEqual(row.error_code, pos.SETTLEMENT_FAILED)

    def test_a_terminal_is_freed_with_polling_off_and_no_refresh(self):
        self.pos_settings(RAZORPAY_POS_POLLING_ENABLED=False)
        held = self.pushed(invoice=self.make_invoice("INV-HELD"), pushed_at=ago(601))
        self.vendor("push", accepted())

        row = pos.create(self.user, self.invoice, self.terminal)

        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(self.reload(held).status, Status.EXPIRED)

    def test_a_payment_whose_credentials_were_removed_still_expires(self):
        row = self.pushed(pushed_at=ago(601))
        self.pos_settings(RAZORPAY_POS_USERNAME="", RAZORPAY_POS_APP_KEY="")
        self.silent_vendor()

        self.assertEqual(self.refresh(row).status, Status.EXPIRED)

    def test_create_cancels_a_blocker_past_its_timeout(self):
        blocker = self.pushed(
            invoice=self.make_invoice("INV-STALE"), pushed_at=ago(151)
        )
        cancel = self.vendor("cancel", pending())
        self.vendor("push", side_effect=AssertionError("pushed"))

        with self.assertRaises(pos.POSError) as caught:
            pos.create(self.user, self.invoice, self.terminal)

        self.assertEqual(caught.exception.code, pos.TERMINAL_BUSY)
        cancel.assert_called_once()
        self.assertEqual(cancel.call_args.kwargs["request_id"], blocker.p2p_request_id)
        blocker = self.reload(blocker)
        self.assertEqual(blocker.status, Status.CANCEL_REQUESTED)
        self.assertEqual(blocker.cancel_source, RazorpayPOSPayment.CancelSource.TIMEOUT)


# --- status answers ----------------------------------------------------------


class TestStatusAnswers(ServiceTestBase):
    def test_waiting_records_the_stage_and_nothing_else(self):
        row = self.pushed(p2p_request_id=FAKE_REQUEST_ID)
        self.vendor_answers(LIVE_STATUS_WAITING)

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(row.vendor_message_code, "P2P_DEVICE_RECEIVED")
        self.assertEqual(ezetap.vendor_stage(row.vendor_message_code), "received")
        self.assertIsNotNone(row.last_status_at)
        self.assertIsNotNone(row.last_polled_at)
        # the vendor's own summary is kept, and decides nothing
        self.assertEqual(row.vendor_data, {"abstract_status": "PROCESSING"})
        self.assertFalse(row.needs_review)
        self.assertEqual(self.sent_body()["origP2pRequestId"], FAKE_REQUEST_ID)
        self.assertEqual(self.vendor_post.call_args.kwargs["timeout"], (3, 4))

    def test_the_poller_waits_longer_for_an_answer(self):
        row = self.pushed(p2p_request_id=FAKE_REQUEST_ID)
        self.vendor_answers(LIVE_STATUS_WAITING)

        self.refresh(row, source=pos.CELERY)

        self.assertEqual(self.vendor_post.call_args.kwargs["timeout"], (3, 8))

    def test_waiting_confirms_an_unconfirmed_push(self):
        row = self.pushed(
            status=Status.UNKNOWN,
            error_code=pos.PUSH_UNCONFIRMED,
            needs_review=True,
            review_reason=pos.PUSH_UNCONFIRMED,
        )
        self.vendor("status", pending(message_code="P2P_DEVICE_SENT"))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(row.error_code, "")
        self.assertEqual(row.vendor_message_code, "P2P_DEVICE_SENT")

    def test_waiting_leaves_a_cancel_requested_row_as_it_is(self):
        row = self.pushed(status=Status.CANCEL_REQUESTED)
        cache.set(pos.cancel_key(row), 1, 60)
        self.vendor("status", pending())

        self.assertEqual(self.refresh(row).status, Status.CANCEL_REQUESTED)

    def test_not_found_soon_after_the_push_is_tolerated(self):
        row = self.pushed(p2p_request_id=FAKE_REQUEST_ID, pushed_at=ago(5))
        self.vendor_answers(LIVE_STATUS_NOT_FOUND)

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PUSHED)
        self.assertFalse(row.needs_review)

    def test_not_found_after_the_grace_is_unconfirmed_and_flagged_once(self):
        for status in (Status.PUSHED, Status.CANCEL_REQUESTED):
            with self.subTest(status):
                row = self.pushed(
                    invoice=self.make_invoice(f"INV-LOST-{status}"),
                    terminal=self.make_terminal(),
                    status=status,
                    pushed_at=ago(31),
                )
                cache.set(pos.cancel_key(row), 1, 60)
                self.vendor(
                    "status", result(ezetap.NOT_FOUND), result(ezetap.NOT_FOUND)
                )

                row = self.refresh(row)
                self.ask_again(row)
                row = self.refresh(row)

                self.assertEqual(row.status, Status.UNKNOWN)
                self.assertEqual(row.review_reason, pos.REQUEST_NOT_FOUND)
                # still asked about
                self.assertTrue(pos.pollable(row))

    def test_a_decline_fails_the_row_and_watches_it(self):
        row = self.pushed(p2p_request_id=FAKE_REQUEST_ID, amount=Decimal(100))
        self.vendor_answers(doc_declined_body(row.reference))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.FAILED)
        self.assertEqual(row.error_code, pos.PAYMENT_DECLINED)
        self.assertEqual(row.vendor_error_code, "EZETAP_1000003")
        self.assertTrue(row.error_message.startswith("Card Declined"))
        self.assertIsNotNone(row.closed_at)
        self.assert_soon(row.watch_until, 900)
        self.assertFalse(self.reconciliations().exists())
        self.assertIsNone(pos.active_payment(self.invoice))

    def test_a_reversal_fails_the_row(self):
        row = self.pushed()
        self.vendor("status", result(ezetap.REVERSED, error=ezetap.PAYMENT_DECLINED))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.FAILED)
        self.assertEqual(row.error_code, pos.PAYMENT_DECLINED)

    def test_a_cancel_on_the_terminal_is_recorded_as_such(self):
        row = self.pushed(p2p_request_id=FAKE_REQUEST_ID)
        self.vendor_answers(LIVE_STATUS_CANCELLED)

        row = self.refresh(row)

        self.assertEqual(row.status, Status.CANCELLED)
        self.assertEqual(row.cancel_source, RazorpayPOSPayment.CancelSource.TERMINAL)
        self.assert_soon(row.watch_until, 900)
        self.assertEqual(row.vendor_data, {"abstract_status": "FAILED"})

    def test_a_cancel_from_care_keeps_its_source(self):
        row = self.pushed(
            p2p_request_id=FAKE_REQUEST_ID,
            status=Status.CANCEL_REQUESTED,
            cancel_source=RazorpayPOSPayment.CancelSource.CARE,
        )
        cache.set(pos.cancel_key(row), 1, 60)
        self.vendor_answers(LIVE_STATUS_CANCELLED)

        row = self.refresh(row)

        self.assertEqual(row.status, Status.CANCELLED)
        self.assertEqual(row.cancel_source, RazorpayPOSPayment.CancelSource.CARE)

    def test_an_expiry_at_the_vendor_closes_the_row(self):
        row = self.pushed()
        self.vendor("status", result(ezetap.EXPIRED))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.EXPIRED)
        self.assert_soon(row.watch_until, 900)

    def test_an_answer_about_another_request_never_settles(self):
        row = self.pushed(p2p_request_id=FAKE_REQUEST_ID)
        self.vendor_answers(doc_authorized_body(row.reference, request_id="OTHER-REQ"))

        with self.assertLogs("care_razorpay.pos", "WARNING"):
            row = self.refresh(row)

        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(row.review_reason, pos.REQUEST_MISMATCH)
        self.assertFalse(self.reconciliations().exists())

    def test_an_error_answer_only_marks_the_attempt(self):
        row = self.pushed(p2p_request_id=FAKE_REQUEST_ID)
        self.vendor_answers(LIVE_AUTH_FAILED)

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PUSHED)
        self.assertIsNone(row.last_status_at)
        self.assertIsNotNone(row.last_polled_at)
        self.assertFalse(row.needs_review)
        self.assertTrue(pos.vendor_reachable())

    def test_no_answer_only_marks_the_attempt(self):
        row = self.pushed()
        self.vendor_answers(requests.ReadTimeout())

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PUSHED)
        self.assertIsNone(row.last_status_at)
        self.assertIsNotNone(row.last_polled_at)
        self.assertFalse(pos.vendor_reachable())

    def test_a_watched_row_changes_only_for_a_payment(self):
        row = self.closed(status=Status.CANCELLED, error_code=pos.TIMED_OUT)
        answers = (
            pending(),
            result(ezetap.FAILED, error=ezetap.PAYMENT_DECLINED),
            result(ezetap.EXPIRED),
            result(ezetap.NOT_FOUND),
            result(ezetap.CANCELLED),
        )
        self.vendor("status", *answers)
        for _ in answers:
            self.ask_again(row)
            row = self.refresh(row)

            self.assertEqual(row.status, Status.CANCELLED)
            self.assertEqual(row.error_code, pos.TIMED_OUT)
            self.assertFalse(row.needs_review)

    def test_rows_with_nothing_to_ask_are_left_alone(self):
        self.silent_vendor()
        rows = (
            self.make_pos_payment(self.invoice, self.terminal),
            self.make_pos_payment(self.make_invoice("INV-NOID"), status=Status.UNKNOWN),
            self.paid_row(),
            self.closed(status=Status.FAILED, watch_until=ago(1)),
            self.make_pos_payment(
                self.make_invoice("INV-REFUSED"),
                status=Status.FAILED,
                error_code="terminal_offline",
            ),
        )
        for row in rows:
            with self.subTest(row.status):
                self.assertFalse(pos.pollable(row))
                before = row.modified_date
                self.assertEqual(self.refresh(row).modified_date, before)


# --- cancel ------------------------------------------------------------------


class TestCancel(ServiceTestBase):
    def test_a_push_past_the_timeout_is_cancelled_not_asked_about(self):
        row = self.pushed(pushed_at=ago(151))
        cancel = self.vendor("cancel", pending())
        self.vendor("status", side_effect=AssertionError("status asked"))

        row = self.refresh(row)

        cancel.assert_called_once_with(
            pos.pos_credentials(self.facility),
            request_id=row.p2p_request_id,
            device_id=self.terminal.device_id,
        )
        self.assertEqual(row.status, Status.CANCEL_REQUESTED)
        self.assertEqual(row.cancel_source, RazorpayPOSPayment.CancelSource.TIMEOUT)
        self.assertEqual(row.error_code, pos.TIMED_OUT)
        self.assertIsNotNone(row.cancel_requested_at)

    def test_a_cashier_cancel_asks_the_vendor_and_waits_for_the_status(self):
        row = self.pushed(p2p_request_id=FAKE_REQUEST_ID)
        self.vendor_answers(LIVE_CANCEL_ACCEPTED, LIVE_STATUS_CANCELLED)

        row = pos.cancel(row.pk, self.user)

        self.assertEqual(row.status, Status.CANCEL_REQUESTED)
        self.assertEqual(row.cancel_source, RazorpayPOSPayment.CancelSource.CARE)
        self.assertEqual(row.cancelled_by, self.user)
        self.assertTrue(
            self.vendor_post.call_args.args[0].endswith("/api/3.0/p2padapter/cancel")
        )
        self.assertEqual(
            self.sent_body()["pushTo"], {"deviceId": self.terminal.device_id}
        )

        row = self.refresh(row)

        self.assertEqual(row.status, Status.CANCELLED)
        self.assertEqual(row.cancel_source, RazorpayPOSPayment.CancelSource.CARE)

    def test_an_unconfirmed_push_with_an_id_can_be_cancelled(self):
        row = self.pushed(status=Status.UNKNOWN)
        cancel = self.vendor("cancel", pending())

        row = pos.cancel(row.pk, self.user)

        self.assertEqual(row.status, Status.CANCEL_REQUESTED)
        cancel.assert_called_once()

    def test_cancel_is_idempotent(self):
        self.silent_vendor()
        requested = self.pushed(status=Status.CANCEL_REQUESTED)
        cache.set(pos.cancel_key(requested), 1, 60)
        rows = (
            requested,
            self.closed(status=Status.CANCELLED, invoice=self.make_invoice("INV-C")),
            self.closed(status=Status.FAILED, invoice=self.make_invoice("INV-F")),
            self.closed(status=Status.EXPIRED, invoice=self.make_invoice("INV-E")),
            self.paid_row(),
            self.make_pos_payment(self.make_invoice("INV-U"), status=Status.UNKNOWN),
        )
        for row in rows:
            with self.subTest(row.status):
                after = pos.cancel(row.pk, self.user)
                self.assertEqual(after.status, row.status)
                self.assertEqual(after.modified_date, row.modified_date)

    def test_a_push_still_in_flight_cannot_be_cancelled(self):
        row = self.make_pos_payment(self.invoice, self.terminal)

        with self.assertRaises(pos.POSError) as caught:
            pos.cancel(row.pk, self.user)

        self.assertEqual(caught.exception.code, pos.PUSH_IN_PROGRESS)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.payment, row)

    def test_a_duplicate_cancel_counts_as_taken(self):
        row = self.pushed(
            p2p_request_id=FAKE_REQUEST_ID, status=Status.CANCEL_REQUESTED
        )
        self.vendor_answers(LIVE_CANCEL_DUPLICATE, LIVE_STATUS_WAITING)

        row = self.refresh(row)

        self.assertEqual(row.status, Status.CANCEL_REQUESTED)
        self.assertEqual(row.error_code, "")
        self.assertFalse(row.needs_review)
        self.assertGreater(cache.ttl(pos.cancel_key(row)), pos.CANCEL_RETRY_INTERVAL)
        # the next refresh asks for the status instead of cancelling again
        row = self.refresh(row)
        self.assertEqual(self.sent_body()["origP2pRequestId"], FAKE_REQUEST_ID)
        self.assertNotIn("pushTo", self.sent_body())

    def test_a_cancel_refused_mid_payment_is_not_repeated_for_a_while(self):
        row = self.pushed(status=Status.CANCEL_REQUESTED)
        self.vendor(
            "cancel",
            result(ezetap.ERROR, ok=False, error=ezetap.PAYMENT_IN_PROGRESS),
        )
        status = self.vendor("status", pending())

        row = self.refresh(row)

        self.assertEqual(row.status, Status.CANCEL_REQUESTED)
        self.assertEqual(row.error_code, pos.PAYMENT_IN_PROGRESS)
        self.assertGreater(cache.ttl(pos.cancel_key(row)), pos.CANCEL_RETRY_INTERVAL)
        self.refresh(row)
        status.assert_called_once()

    def test_an_unanswered_cancel_is_sent_again_after_the_interval(self):
        row = self.pushed(status=Status.CANCEL_REQUESTED)
        cancel = self.vendor(
            "cancel",
            ezetap.POSUnreachable("cancel", sent=True, reason="ReadTimeout"),
            pending(),
        )
        status = self.vendor("status", pending())

        self.refresh(row, source=pos.CELERY)
        self.assertLessEqual(cache.ttl(pos.cancel_key(row)), pos.CANCEL_RETRY_INTERVAL)
        # within the interval the poller asks for the status instead
        self.refresh(row, source=pos.CELERY)
        cache.delete(pos.cancel_key(row))
        self.refresh(row, source=pos.CELERY)

        self.assertEqual(cancel.call_count, 2)
        status.assert_called_once()
        self.assertEqual(self.reload(row).status, Status.CANCEL_REQUESTED)

    def test_a_cancel_the_vendor_does_not_know_changes_nothing(self):
        row = self.pushed(status=Status.CANCEL_REQUESTED)
        self.vendor_answers(LIVE_CANCEL_NOT_FOUND)

        row = self.refresh(row)

        self.assertEqual(row.status, Status.CANCEL_REQUESTED)
        self.assertEqual(row.error_code, "")
        self.assertFalse(row.needs_review)

    def test_a_cancel_while_the_vendor_is_down_is_left_to_the_poller(self):
        row = self.pushed()
        cache.set(pos.VENDOR_DOWN_KEY, 1, 60)
        cancel = self.vendor("cancel", pending())

        row = pos.cancel(row.pk, self.user)

        self.assertEqual(row.status, Status.CANCEL_REQUESTED)
        cancel.assert_not_called()
        self.refresh(row, source=pos.CELERY)
        cancel.assert_called_once()

    def reported_paid_near_the_timeout(self) -> tuple[RazorpayPOSPayment, Mock, Mock]:
        """Paid at the vendor just before the timeout; CARE failed to record it."""
        row = self.pushed(pushed_at=ago(140))
        status = self.vendor("status", return_value=self.paid(row))
        broken = self.start(
            patch.object(pos, "record_payment", side_effect=RuntimeError("boom"))
        )
        row = self.refresh(row)
        self.assertEqual(
            (row.status, row.error_code), (Status.PUSHED, pos.SETTLEMENT_FAILED)
        )
        RazorpayPOSPayment.objects.filter(pk=row.pk).update(pushed_at=ago(151))
        self.ask_again(row)
        return row, status, broken

    def test_a_payment_reported_paid_is_never_cancelled(self):
        row, status, broken = self.reported_paid_near_the_timeout()
        cancel = self.vendor("cancel", pending())

        row = self.refresh(row)

        cancel.assert_not_called()
        self.assertEqual(status.call_count, 2)
        self.assertEqual(
            (row.status, row.error_code), (Status.PUSHED, pos.SETTLEMENT_FAILED)
        )
        self.assertEqual(pos.unrecorded_payment(self.invoice), row)

        broken.side_effect = real_record_payment
        self.ask_again(row)
        row = self.refresh(row)

        cancel.assert_not_called()
        self.assertEqual(row.status, Status.PAID)
        self.assertEqual(row.cancel_source, "")
        self.assertEqual(self.reconciliations().count(), 1)

    def test_the_cashier_cannot_cancel_a_payment_reported_paid(self):
        row = self.pushed(error_code=pos.SETTLEMENT_FAILED, txn_id=FAKE_TXN_ID)
        self.silent_vendor()

        self.assertFalse(pos.can_cancel(row))
        after = pos.cancel(row.pk, self.user)

        self.assertEqual(after.status, Status.PUSHED)
        self.assertEqual(after.cancel_source, "")
        self.assertEqual(after.modified_date, row.modified_date)

    def test_a_timeout_cancel_rechecks_for_a_payment_under_the_lock(self):
        row = self.pushed(pushed_at=ago(151))
        cancel = self.vendor("cancel", pending())
        decide = pos._cancel_due  # noqa: SLF001

        def reported_meanwhile(current, now):
            due = decide(current, now)
            # another writer stores a paid answer it could not record
            RazorpayPOSPayment.objects.filter(pk=current.pk).update(
                error_code=pos.SETTLEMENT_FAILED
            )
            return due

        with patch.object(pos, "_cancel_due", side_effect=reported_meanwhile):
            row = self.refresh(row)

        cancel.assert_not_called()
        self.assertEqual(
            (row.status, row.error_code, row.cancel_source),
            (Status.PUSHED, pos.SETTLEMENT_FAILED, ""),
        )

    def test_a_cancel_refused_mid_payment_keeps_a_payment_reported_meanwhile(self):
        row = self.pushed(status=Status.CANCEL_REQUESTED)

        def refused(creds, **kwargs):
            # the vendor's paid answer arrived, and failed to record, meanwhile
            RazorpayPOSPayment.objects.filter(pk=row.pk).update(
                error_code=pos.SETTLEMENT_FAILED
            )
            return result(ezetap.ERROR, ok=False, error=ezetap.PAYMENT_IN_PROGRESS)

        self.vendor("cancel", side_effect=refused)

        row = self.refresh(row)

        self.assertEqual(row.error_code, pos.SETTLEMENT_FAILED)


# --- settlement --------------------------------------------------------------


class TestSettlement(ServiceTestBase):
    def test_a_payment_is_recorded_once_as_a_deposit(self):
        location = baker.make("emr.FacilityLocation", facility=self.facility)
        RazorpayPOSTerminal.objects.filter(pk=self.terminal.pk).update(
            location=location, name="Billing counter"
        )
        row = self.pushed()
        self.vendor("status", self.paid(row))

        row = self.refresh(row)
        self.refresh(row)

        self.assertEqual(self.reconciliations().count(), 1)
        reconciliation = self.reconciliations().get()
        self.assertEqual(reconciliation.kind, "deposit")
        self.assertEqual(reconciliation.method, "ccca")
        self.assertEqual(reconciliation.reference_number, FAKE_TXN_ID)
        self.assertEqual(reconciliation.authorization, "AUTH01")
        self.assertEqual(reconciliation.amount, Decimal(100))
        self.assertEqual(reconciliation.created_by, self.user)
        self.assertEqual(reconciliation.updated_by, self.user)
        self.assertEqual(reconciliation.location, location)
        self.assertEqual(reconciliation.payment_datetime, PAID_AT)
        self.assertEqual(reconciliation.status, "active")
        self.assertEqual(reconciliation.outcome, "complete")
        self.assertEqual(
            reconciliation.note, "Collected on Razorpay POS terminal Billing counter."
        )
        self.assertEqual(
            reconciliation.extensions,
            {
                "care_razorpay__pos": {
                    **TXN_DETAILS,
                    "pos_payment_id": str(row.external_id),
                    "terminal_name": "Billing counter",
                }
            },
        )
        self.assertEqual(row.status, Status.PAID)
        self.assertEqual(row.reconciliation, reconciliation)
        self.assertEqual(row.txn_id, FAKE_TXN_ID)
        self.assertEqual(row.paid_amount, Decimal(100))
        self.assertEqual(row.method, "ccca")
        self.assertEqual(row.vendor_data, DETAILS)
        self.assertIsNotNone(row.closed_at)
        self.assertIsNone(row.watch_until)
        self.assertFalse(row.needs_review)
        self.assertFalse(pos.pollable(row))
        ledger = RazorpayCapturedPayment.objects.get(invoice=self.invoice)
        self.assertEqual(ledger.channel, RazorpayCapturedPayment.Channel.POS)
        self.assertEqual(ledger.reference, FAKE_TXN_ID)
        self.rebalance.assert_called_once_with(self.account.id)
        self.assertIsNone(pos.active_payment(self.invoice))

    def test_the_method_follows_how_the_customer_paid(self):
        cases = (
            ("CARD", "CREDIT", "ALL", "ccca"),
            ("CARD", "DEBIT", "ALL", "debc"),
            ("", "CREDIT", "ALL", "ccca"),
            ("UPI", "", "ALL", "ddpo"),
            ("BHARATQR", "", "ALL", "ddpo"),
            ("CASH", "", "ALL", "cash"),
            ("CHEQUE", "", "ALL", "chck"),
            ("WALLET", "", "ALL", "debc"),
            # a guess, so it is flagged
            ("", "", "ALL", "debc"),
            ("", "", "UPI", "ddpo"),
        )
        for payment_mode, card_type, mode, method in cases:
            with self.subTest(
                payment_mode=payment_mode, card_type=card_type, mode=mode
            ):
                invoice = self.make_invoice(f"INV-M-{next(_txn_ids)}")
                row = self.pushed(invoice=invoice, mode=mode)
                self.vendor(
                    "status",
                    self.paid(
                        row,
                        txn_id=new_txn_id(),
                        payment_mode=payment_mode,
                        card_type=card_type,
                    ),
                )

                row = self.refresh(row)

                self.assertEqual(row.method, method)
                self.assertEqual(self.reconciliations(invoice).get().method, method)
                self.assertEqual(
                    pos.PAYMENT_MODE_UNKNOWN in row.review_reason.splitlines(),
                    (payment_mode, card_type, mode) == ("", "", "ALL"),
                )

    def test_a_location_of_another_facility_is_not_recorded(self):
        other = self.create_facility(self.user)
        RazorpayPOSTerminal.objects.filter(pk=self.terminal.pk).update(
            location=baker.make("emr.FacilityLocation", facility=other)
        )
        row = self.pushed()
        self.vendor("status", self.paid(row))

        self.refresh(row)

        self.assertIsNone(self.reconciliations().get().location)

    def test_each_reason_found_in_the_answer_is_flagged_and_noted(self):
        cases = (
            (pos.VENDOR_AMOUNT_MISSING, {"amount": None}, {}, Decimal(100)),
            (pos.VENDOR_AMOUNT_DIFFERS, {"amount": Decimal(90)}, {}, Decimal(90)),
            (pos.REFERENCE_MISMATCH, {"reference_matches": False}, {}, None),
            (pos.TIP_OR_CASHBACK, {"tip_amount": Decimal(5)}, {}, None),
            (pos.TIP_OR_CASHBACK, {"cashback_amount": Decimal(5)}, {}, None),
            (pos.CURRENCY_NOT_INR, {"currency": "USD"}, {}, None),
            (
                pos.MESSAGE_CODE_UNEXPECTED,
                {"message_code": "P2P_DEVICE_RECEIVED"},
                {},
                None,
            ),
            (pos.MODE_DIFFERS, {"payment_mode": "UPI"}, {"mode": "CARD"}, None),
            (
                pos.PAYMENT_MODE_UNKNOWN,
                {"payment_mode": "", "card_type": ""},
                {},
                None,
            ),
            (pos.TXN_ID_MISSING, {"txn_id": ""}, {}, None),
        )
        for code, answer, row_fields, recorded in cases:
            with self.subTest(code, **{k: str(v) for k, v in answer.items()}):
                invoice = self.make_invoice(f"INV-R-{next(_txn_ids)}")
                row = self.pushed(invoice=invoice, **row_fields)
                answer.setdefault("txn_id", new_txn_id())
                self.vendor("status", self.paid(row, **answer))

                row = self.refresh(row)

                self.assertEqual(row.status, Status.PAID)
                self.assertEqual(row.review_reason, code)
                reconciliation = self.reconciliations(invoice).get()
                self.assertEqual(
                    reconciliation.note,
                    f"Collected on Razorpay POS terminal {self.terminal.name}. "
                    f"Needs review: {pos.REVIEW_NOTES[code]}",
                )
                self.assertEqual(reconciliation.amount, recorded or row.amount)
                self.assertEqual(
                    reconciliation.reference_number,
                    answer["txn_id"] or row.p2p_request_id,
                )

    def test_a_clean_answer_flags_nothing(self):
        row = self.pushed()
        self.vendor("status", self.paid(row))

        row = self.refresh(row)

        self.assertEqual(row.review_reason, "")
        self.assertNotIn("Needs review", self.reconciliations().get().note)

    def test_an_amount_of_zero_or_none_records_the_amount_requested(self):
        bodies = (
            {"amount": 0, "amountOriginal": 0},
            {"amount": "", "amountOriginal": None},
        )
        for overrides in bodies:
            with self.subTest(**{k: str(v) for k, v in overrides.items()}):
                invoice = self.make_invoice(f"INV-Z-{next(_txn_ids)}")
                row = self.pushed(invoice=invoice, p2p_request_id=FAKE_REQUEST_ID)
                self.vendor_answers(
                    doc_authorized_body(row.reference, txnId=new_txn_id(), **overrides)
                )

                row = self.refresh(row)

                self.assertEqual(row.status, Status.PAID)
                self.assertEqual(row.paid_amount, row.amount)
                self.assertIn(pos.VENDOR_AMOUNT_MISSING, row.review_reason)
                self.assertEqual(self.reconciliations(invoice).get().amount, row.amount)
                RazorpayPOSPayment.objects.filter(pk=row.pk).update(
                    p2p_request_id=new_request_id()
                )

    def test_the_writers_reasons_are_kept_once(self):
        self.make_reconciliation(self.invoice, Decimal(60), reference="cash-1")
        row = self.pushed(amount=Decimal(100))
        self.vendor("status", self.paid(row, txn_id=""))

        row = self.refresh(row)

        over = "amount 100.00 exceeds the outstanding balance of 40.00"
        self.assertEqual(row.review_reason.splitlines(), [pos.TXN_ID_MISSING, over])
        note = self.reconciliations().exclude(reference_number="cash-1").get().note
        self.assertEqual(note.count(over), 1)
        self.assertEqual(note.count(pos.REVIEW_NOTES[pos.TXN_ID_MISSING]), 1)

    def test_a_payment_after_the_row_closed_is_recorded_for_review(self):
        for status in (Status.CANCELLED, Status.EXPIRED, Status.FAILED):
            with self.subTest(status):
                invoice = self.make_invoice(f"INV-LATE-{status}")
                row = self.closed(status=status, invoice=invoice)
                self.vendor("status", self.paid(row, txn_id=new_txn_id()))

                row = self.refresh(row)

                self.assertEqual(row.status, Status.PAID)
                self.assertEqual(row.review_reason, pos.PAID_AFTER_CLOSE)
                self.assertIn(
                    pos.REVIEW_NOTES[pos.PAID_AFTER_CLOSE],
                    self.reconciliations(invoice).get().note,
                )

    def test_vendor_fields_outside_the_whitelist_are_never_stored(self):
        row = self.pushed(p2p_request_id=FAKE_REQUEST_ID)
        self.vendor_answers(doc_authorized_body(row.reference))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PAID)
        stored = json.dumps([row.vendor_data, self.reconciliations().get().extensions])
        for name, value in SENSITIVE_VALUES.items():
            with self.subTest(name):
                self.assertNotIn(value, stored)
        self.assertEqual(row.vendor_data["card_last4"], "4242")

    def test_a_removed_terminal_is_still_settled_on(self):
        row = self.pushed()
        self.terminal.delete()
        self.vendor("status", self.paid(row))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PAID)
        self.assertIn(self.terminal.name, self.reconciliations().get().note)

    def test_a_recording_failure_keeps_the_evidence_and_frees_the_terminal_at_the_third(
        self,
    ):
        row = self.pushed()
        status = self.vendor("status", return_value=self.paid(row))
        broken = self.start(
            patch.object(pos, "record_payment", side_effect=RuntimeError("boom"))
        )

        with self.assertLogs("care_razorpay.pos", "ERROR") as logs:
            row = self.refresh(row)
        self.assertEqual(len([o for o in logs.output if "ERROR" in o]), 1)
        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(row.error_code, pos.SETTLEMENT_FAILED)
        self.assertEqual(row.settle_failures, 1)
        self.assertEqual(row.txn_id, FAKE_TXN_ID)
        self.assertEqual(row.paid_amount, Decimal(100))
        self.assertEqual(row.method, "ccca")
        self.assertEqual(row.vendor_data, DETAILS)
        self.assertEqual(row.review_reason, pos.SETTLEMENT_FAILED)
        self.assertFalse(self.reconciliations().exists())
        self.assertFalse(RazorpayCapturedPayment.objects.exists())

        self.ask_again(row)
        with self.assertNoLogs("care_razorpay.pos", "ERROR"):
            row = self.refresh(row)
        self.assertEqual(row.status, Status.PUSHED)
        self.ask_again(row)
        row = self.refresh(row)

        self.assertEqual(row.settle_failures, 3)
        self.assertEqual(row.status, Status.FAILED)
        self.assertIsNotNone(row.closed_at)
        self.assertTrue(pos.pollable(row))
        # the terminal is free; the invoice waits until the payment is recorded
        self.assertEqual(pos.blocked_code(self.invoice), pos.UNRECORDED_PAYMENT)
        self.vendor("push", accepted())
        other = pos.create(self.user, self.make_invoice("INV-NEXT"), self.terminal)
        self.assertEqual(other.status, Status.PUSHED)
        RazorpayPOSPayment.objects.filter(pk=other.pk).update(status=Status.CANCELLED)

        # retried long after any watch, with no limit, until it is recorded
        broken.side_effect = real_record_payment
        RazorpayPOSPayment.objects.filter(pk=row.pk).update(
            last_polled_at=ago(pos.SETTLE_RETRY_INTERVAL + 1), watch_until=None
        )
        self.ask_again(row)
        pos.poll_payments()

        row = self.reload(row)
        self.assertEqual(row.status, Status.PAID)
        self.assertEqual(row.error_code, "")
        self.assertEqual(self.reconciliations().count(), 1)
        self.assertGreaterEqual(status.call_count, 4)
        self.assertIsNone(pos.blocked_code(self.invoice))

    def test_after_repeated_failures_the_write_is_pared_down(self):
        RazorpayPOSTerminal.objects.filter(pk=self.terminal.pk).update(
            location=baker.make("emr.FacilityLocation", facility=self.facility)
        )
        row = self.closed(
            status=Status.FAILED,
            error_code=pos.SETTLEMENT_FAILED,
            settle_failures=pos.SETTLE_FAILURE_LIMIT,
            watch_until=None,
        )
        self.vendor("status", self.paid(row))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PAID)
        reconciliation = self.reconciliations().get()
        self.assertIsNone(reconciliation.location)
        self.assertEqual(
            reconciliation.extensions,
            {"care_razorpay__pos": {"pos_payment_id": str(row.external_id)}},
        )
        # a row closed by its own failures was not paid "after close"
        self.assertNotIn(pos.PAID_AFTER_CLOSE, row.review_reason)

    def test_a_transaction_paid_on_another_payment_is_a_conflict(self):
        self.paid_row(txn_id=FAKE_TXN_ID)
        row = self.pushed()
        self.vendor("status", self.paid(row))

        with self.assertLogs("care_razorpay.pos", "ERROR"):
            row = self.refresh(row)

        self.assertEqual(row.status, Status.FAILED)
        self.assertEqual(row.error_code, pos.SETTLEMENT_CONFLICT)
        self.assertIn(pos.SETTLEMENT_CONFLICT, row.review_reason)
        self.assertEqual(row.txn_id, FAKE_TXN_ID)
        self.assertIsNone(row.reconciliation)
        self.assertFalse(self.reconciliations().exists())
        self.assertFalse(pos.pollable(row))

    def test_a_payment_recorded_by_hand_is_linked(self):
        existing = self.make_reconciliation(self.invoice, reference=FAKE_TXN_ID)
        row = self.pushed()
        self.vendor("status", self.paid(row))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PAID)
        self.assertEqual(row.reconciliation, existing)
        self.assertIn(pos.ALREADY_RECORDED, row.review_reason)
        self.assertEqual(self.reconciliations().count(), 1)

    def test_a_reconciliation_of_another_pos_payment_is_a_conflict(self):
        earlier = self.paid_row(invoice=self.invoice, txn_id=FAKE_TXN_ID)
        row = self.closed(status=Status.CANCELLED)
        self.vendor("status", self.paid(row))

        row = self.refresh(row)

        self.assertEqual(row.error_code, pos.SETTLEMENT_CONFLICT)
        self.assertIsNone(row.reconciliation)
        self.assertEqual(self.reload(earlier).status, Status.PAID)

    def test_an_invoice_busy_with_another_channel_is_recorded_later(self):
        row = self.pushed()
        self.vendor("status", self.paid(row))

        with patch.object(pos, "record_payment", side_effect=ObjectLocked()):
            row = self.refresh(row)

        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(row.settle_failures, 0)
        self.assertEqual(row.error_code, "")
        self.assertFalse(row.needs_review)

    def test_a_rebalance_that_cannot_run_now_is_queued(self):
        self.rebalance.side_effect = ObjectLocked()
        row = self.pushed()
        self.vendor("status", self.paid(row))

        with self.assertLogs("care_razorpay.pos", "WARNING"):
            row = self.refresh(row)

        self.assertEqual(row.status, Status.PAID)
        self.rebalance.delay.assert_called_once_with(self.account.id)

    def test_an_unrecorded_payment_keeps_its_guard_past_the_hard_cap(self):
        row = self.pushed(pushed_at=ago(140))
        self.vendor("status", return_value=self.paid(row))
        cancel = self.vendor("cancel", pending())
        self.start(patch.object(pos, "record_payment", side_effect=RuntimeError))
        row = self.refresh(row)
        RazorpayPOSPayment.objects.filter(pk=row.pk).update(pushed_at=ago(151))
        self.ask_again(row)
        self.refresh(row)

        # the vendor goes quiet past the hard cap
        RazorpayPOSPayment.objects.filter(pk=row.pk).update(pushed_at=ago(601))
        pos.advance_clock()

        row = self.reload(row)
        cancel.assert_not_called()
        self.assertEqual(
            (row.status, row.error_code), (Status.EXPIRED, pos.SETTLEMENT_FAILED)
        )
        self.assertEqual(row.cancel_source, "")
        self.assertEqual(pos.unrecorded_payment(self.invoice), row)
        self.assertEqual(pos.blocked_code(self.invoice), pos.UNRECORDED_PAYMENT)
        # retried after the watch, with no age limit
        RazorpayPOSPayment.objects.filter(pk=row.pk).update(
            watch_until=ago(1), last_polled_at=ago(pos.SETTLE_RETRY_INTERVAL + 1)
        )
        now = care_now()
        retries, _ = pos._due_groups(now)[2]  # noqa: SLF001
        self.assertTrue(RazorpayPOSPayment.objects.filter(retries, pk=row.pk).exists())
        self.assertTrue(pos.pollable(self.reload(row), now))

    def test_a_late_payment_keeps_its_reason_when_the_first_recording_fails(self):
        row = self.closed(status=Status.CANCELLED)
        self.vendor("status", return_value=self.paid(row))
        broken = self.start(
            patch.object(pos, "record_payment", side_effect=RuntimeError("boom"))
        )

        row = self.refresh(row)

        self.assertEqual(
            (row.status, row.error_code), (Status.CANCELLED, pos.SETTLEMENT_FAILED)
        )
        broken.side_effect = real_record_payment
        self.ask_again(row)
        row = self.refresh(row)

        self.assertEqual(row.status, Status.PAID)
        self.assertEqual(
            row.review_reason.splitlines(),
            [pos.PAID_AFTER_CLOSE, pos.SETTLEMENT_FAILED],
        )
        self.assertIn(
            pos.REVIEW_NOTES[pos.PAID_AFTER_CLOSE], self.reconciliations().get().note
        )

    def test_a_payment_made_before_the_cancel_took_is_recorded(self):
        row = self.pushed(
            status=Status.CANCEL_REQUESTED,
            cancel_source=RazorpayPOSPayment.CancelSource.CARE,
        )
        cache.set(pos.cancel_key(row), 1, 60)
        self.vendor("cancel", side_effect=AssertionError("cancelled again"))
        self.vendor("status", self.paid(row))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PAID)
        self.assertEqual(row.review_reason, "")
        self.assertEqual(self.reconciliations().count(), 1)
        self.assertEqual(row.cancel_source, RazorpayPOSPayment.CancelSource.CARE)

    def test_a_payment_wins_over_a_closing_message_code(self):
        row = self.pushed(
            status=Status.CANCEL_REQUESTED, p2p_request_id=FAKE_REQUEST_ID
        )
        cache.set(pos.cancel_key(row), 1, 60)
        self.vendor_answers(
            doc_authorized_body(
                row.reference,
                amount=100.0,
                amountOriginal=100.0,
                messageCode="P2P_STATUS_IN_CANCELED_FROM_EXTERNAL_SYSTEM",
                realCode="P2P_STATUS_IN_CANCELED_FROM_EXTERNAL_SYSTEM",
            )
        )

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PAID)
        self.assertEqual(row.review_reason, pos.MESSAGE_CODE_UNEXPECTED)
        self.assertEqual(self.reconciliations().get().amount, Decimal(100))

    def test_an_unconfirmed_push_that_was_paid_is_recorded(self):
        row = self.pushed(
            status=Status.UNKNOWN,
            error_code=pos.PUSH_UNCONFIRMED,
            needs_review=True,
            review_reason=pos.PUSH_UNCONFIRMED,
        )
        self.vendor("status", self.paid(row))

        row = self.refresh(row)

        self.assertEqual(row.status, Status.PAID)
        self.assertEqual(row.error_code, "")
        self.assertEqual(row.review_reason, pos.PUSH_UNCONFIRMED)
        self.assertEqual(row.reconciliation, self.reconciliations().get())

    def test_a_second_paid_answer_changes_nothing(self):
        row = self.pushed()
        self.vendor("status", self.paid(row))
        row = self.refresh(row)
        before = self.reload(row).modified_date

        self.assertFalse(pos.apply(row.pk, self.paid(row)))

        row = self.reload(row)
        self.assertEqual(row.modified_date, before)
        self.assertEqual(row.review_reason, "")
        self.assertEqual(self.reconciliations().count(), 1)


# --- throttle and vendor-down ------------------------------------------------


class TestThrottle(ServiceTestBase):
    def test_one_status_call_per_interval(self):
        self.pos_settings(RAZORPAY_POS_STATUS_MIN_INTERVAL=30)
        row = self.pushed()
        status = self.vendor("status", return_value=pending())

        self.refresh(row)
        self.refresh(row, source=pos.CELERY)

        status.assert_called_once()
        self.assertGreater(cache.ttl(pos.status_key(row)), 25)
        self.assertLessEqual(
            cache.ttl(pos.status_key(row)), settings_value("STATUS_MIN_INTERVAL")
        )

    def test_a_slow_call_is_never_asked_twice(self):
        row = self.pushed()
        nested = []

        def slow(creds, **kwargs):
            nested.append(pos.refresh(row.pk))
            return pending()

        status = self.vendor("status", side_effect=slow)

        self.refresh(row)

        status.assert_called_once()
        self.assertEqual(len(nested), 1)

    def test_while_the_vendor_is_down_only_the_poller_asks(self):
        row = self.pushed()
        status = self.vendor(
            "status",
            ezetap.POSUnreachable("status", sent=True, reason="ReadTimeout"),
            pending(),
        )

        self.refresh(row)
        self.ask_again(row)
        self.refresh(row)
        self.assertEqual(status.call_count, 1)
        self.assertFalse(pos.vendor_reachable())

        self.refresh(row, source=pos.CELERY)

        self.assertEqual(status.call_count, 2)
        self.assertTrue(pos.vendor_reachable())

    def test_missing_credentials_skip_the_vendor_and_warn_once(self):
        row = self.pushed()
        self.pos_settings(RAZORPAY_POS_APP_KEY="")
        self.silent_vendor()

        with self.assertLogs("care_razorpay.pos", "WARNING") as logs:
            self.refresh(row)
            self.ask_again(row)
            self.refresh(row)

        self.assertEqual(len(logs.output), 1)
        self.assertIn("credentials missing", logs.output[0])


def settings_value(name: str):
    return getattr(pos.settings, f"RAZORPAY_POS_{name}")


# --- poller ------------------------------------------------------------------


class TestPoller(ServiceTestBase):
    def answer_pending(self) -> Mock:
        return self.vendor(
            "status",
            side_effect=lambda creds, **kwargs: pending(
                request_id=kwargs["request_id"]
            ),
        )

    def asked(self, status: Mock) -> list[str]:
        return [call.kwargs["request_id"] for call in status.call_args_list]

    def test_it_is_scheduled_only_where_pos_can_be_used(self):
        cases = (
            ({}, True),
            ({"RAZORPAY_POS_BASE_URL": ""}, False),
            ({"RAZORPAY_POS_POLLING_ENABLED": False}, False),
        )
        for overrides, scheduled in cases:
            with self.subTest(**{k: str(v) for k, v in overrides.items()}):
                self.configure_pos(**overrides)
                sender = Mock()

                with self.assertLogs("care_razorpay.tasks", "INFO") as logs:
                    tasks.setup_periodic_tasks(sender)

                entries = {
                    call.kwargs["name"]: call.args
                    for call in sender.add_periodic_task.call_args_list
                }
                self.assertEqual("razorpay_poll_pos_payments" in entries, scheduled)
                if scheduled:
                    self.assertEqual(entries["razorpay_poll_pos_payments"][0], 10)
                line = next(o for o in logs.output if "pos_poll" in o)
                self.assertIn(f"scheduled={scheduled}", line)
                self.assertNotIn(FAKE_BASE_URL, line)
                self.assertNotIn(FAKE_API_KEY, line)

    def test_the_task_does_nothing_where_pos_cannot_be_used(self):
        with patch.object(pos, "poll_payments") as poll:
            self.configure_pos(RAZORPAY_POS_POLLING_ENABLED=False)
            tasks.poll_pos_payments()
            self.configure_pos(RAZORPAY_POS_BASE_URL="")
            tasks.poll_pos_payments()
            poll.assert_not_called()

            self.configure_pos(RAZORPAY_POS_POLLING_ENABLED=True)
            tasks.poll_pos_payments()
            poll.assert_called_once()

    def test_live_rows_go_first_and_every_watched_row_is_reached(self):
        watched = [self.closed() for _ in range(60)]
        live = self.pushed(invoice=self.make_invoice("INV-LIVE"))
        status = self.answer_pending()

        pos.poll_payments()

        self.assertEqual(self.asked(status)[0], live.p2p_request_id)
        self.assertEqual(status.call_count, 1 + pos.WATCHED_LIMIT)
        for _ in range(5):
            pos.poll_payments()
        self.assertEqual(
            set(self.asked(status)) - {live.p2p_request_id},
            {row.p2p_request_id for row in watched},
        )

    def test_a_watched_row_is_asked_about_once_a_minute(self):
        row = self.closed()
        status = self.answer_pending()

        pos.poll_payments()
        self.ask_again(row)
        pos.poll_payments()
        self.assertEqual(status.call_count, 1)

        RazorpayPOSPayment.objects.update(last_polled_at=ago(pos.WATCH_INTERVAL + 1))
        self.ask_again(row)
        pos.poll_payments()

        self.assertEqual(status.call_count, 2)

    def test_an_unrecorded_payment_is_retried_every_five_minutes(self):
        row = self.closed(
            status=Status.FAILED,
            error_code=pos.SETTLEMENT_FAILED,
            watch_until=None,
            last_polled_at=ago(60),
        )
        status = self.answer_pending()

        pos.poll_payments()
        status.assert_not_called()

        RazorpayPOSPayment.objects.filter(pk=row.pk).update(
            last_polled_at=ago(pos.SETTLE_RETRY_INTERVAL + 1)
        )
        self.ask_again(row)
        pos.poll_payments()

        self.assertEqual(self.asked(status), [row.p2p_request_id])

    def test_one_failing_row_does_not_stop_the_rest(self):
        rows = [
            self.pushed(
                invoice=self.make_invoice(f"INV-ISO-{n}"), terminal=self.make_terminal()
            )
            for n in range(3)
        ]
        self.answer_pending()
        real_apply = pos.apply

        def apply(pk, result, now=None):
            if pk == rows[0].pk:
                raise RuntimeError
            return real_apply(pk, result, now)

        with (
            patch.object(pos, "apply", side_effect=apply) as applied,
            self.assertLogs("care_razorpay.pos", "WARNING") as logs,
        ):
            pos.poll_payments()

        self.assertEqual(applied.call_count, 3)
        self.assertIn(f"payment {rows[0].pk} failed: RuntimeError", logs.output[0])
        for row in rows[1:]:
            self.assertIsNotNone(self.reload(row).last_status_at)

    def test_two_transport_failures_end_the_tick(self):
        for n in range(4):
            self.pushed(
                invoice=self.make_invoice(f"INV-DOWN-{n}"),
                terminal=self.make_terminal(),
            )
        status = self.vendor(
            "status",
            side_effect=ezetap.POSUnreachable(
                "status", sent=True, reason="ReadTimeout"
            ),
        )

        with self.assertLogs("care_razorpay.pos", "WARNING"):
            pos.poll_payments()

        self.assertEqual(status.call_count, pos.TRANSPORT_FAILURE_LIMIT)

    def test_every_group_gets_a_row_when_the_time_is_up(self):
        live = [
            self.pushed(
                invoice=self.make_invoice(f"INV-T-{n}"), terminal=self.make_terminal()
            )
            for n in range(2)
        ]
        watched = [self.closed() for _ in range(2)]
        retries = [
            self.closed(
                status=Status.FAILED, error_code=pos.SETTLEMENT_FAILED, watch_until=None
            )
            for _ in range(2)
        ]
        status = self.answer_pending()

        with patch.object(pos, "LIVE_BUDGET", 0), patch.object(pos, "TICK_BUDGET", 0):
            pos.poll_payments()

        asked = self.asked(status)
        self.assertEqual(len(asked), 3)
        for group in (live, watched, retries):
            self.assertEqual(len({row.p2p_request_id for row in group} & set(asked)), 1)

    def test_nothing_due_calls_nothing_and_takes_no_lock(self):
        self.paid_row()
        self.closed(status=Status.FAILED, watch_until=ago(1))
        self.silent_vendor()

        with patch.object(pos, "Lock") as lock:
            pos.poll_payments()

        lock.assert_not_called()

    def test_a_tick_still_running_is_left_alone(self):
        self.pushed()
        status = self.answer_pending()
        held = Lock(pos.POLL_LOCK_KEY, 30)
        held.acquire()
        self.addCleanup(held.release)

        with self.assertLogs("care_razorpay.pos", "INFO") as logs:
            pos.poll_payments()

        status.assert_not_called()
        self.assertIn("still running", logs.output[0])

    def test_the_clock_runs_on_every_tick(self):
        row = self.pushed(pushed_at=ago(601))
        status = self.answer_pending()

        with self.assertLogs("care_razorpay.pos", "ERROR"):
            pos.poll_payments()

        row = self.reload(row)
        self.assertEqual(row.status, Status.EXPIRED)
        # and is then watched for a late payment
        self.assertEqual(self.asked(status), [row.p2p_request_id])

    def test_a_payment_is_recorded_without_any_browser(self):
        row = self.pushed()
        self.vendor("status", self.paid(row))

        pos.poll_payments()

        self.assertEqual(self.reload(row).status, Status.PAID)
        self.assertEqual(self.reconciliations().count(), 1)
        self.rebalance.assert_called_once_with(self.account.id)


class TestHelpers(ServiceTestBase):
    def test_timeout_and_cancel_follow_the_row(self):
        row = self.pushed(pushed_at=datetime(2026, 1, 1, tzinfo=UTC))

        self.assertEqual(row.pushed_at + timedelta(seconds=150), pos.timeout_at(row))
        self.assertTrue(pos.can_cancel(row))
        self.assertIsNone(pos.timeout_at(RazorpayPOSPayment(status=Status.INITIATING)))
        self.assertFalse(pos.can_cancel(RazorpayPOSPayment(status=Status.UNKNOWN)))

    def test_active_payments_of_a_facility(self):
        self.assertFalse(pos.has_active_payments(self.facility.pk))
        row = self.pushed(pushed_at=ago(601))
        # the clock runs first: a row past the hard cap holds nothing
        self.assertFalse(pos.has_active_payments(self.facility.pk))
        self.assertEqual(self.reload(row).status, Status.EXPIRED)
        self.pushed(invoice=self.make_invoice("INV-ACT"))
        self.assertTrue(pos.has_active_payments(self.facility.pk))

    def test_the_error_body(self):
        row = self.pushed()
        error = pos.POSError(
            pos.TERMINAL_BUSY, "In use.", status_code=409, field="terminal", payment=row
        )

        self.assertEqual(
            error.body(lambda payment: {"id": str(payment.external_id)}),
            {
                "code": pos.TERMINAL_BUSY,
                "detail": "In use.",
                "field": "terminal",
                "payment": {"id": str(row.external_id)},
            },
        )
        self.assertEqual(
            pos.POSError(pos.AMOUNT_INVALID, "Bad.").body(),
            {"code": pos.AMOUNT_INVALID, "detail": "Bad."},
        )
