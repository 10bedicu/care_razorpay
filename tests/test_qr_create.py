from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import requests
from care_razorpay.api.serializers.qr_code import CreateQRCodeRequest, QRCode
from care_razorpay.api.viewsets import qr_code as qr_code_views
from care_razorpay.models import RazorpayCapturedPayment, RazorpayQRCode
from care_razorpay.webhooks import dispatch_qr_code_event
from django.core.cache import cache
from pydantic import ValidationError
from razorpay.errors import BadRequestError, GatewayError, ServerError

from care.emr.locks.billing import InvoiceLock
from care.utils.lock import ObjectLocked
from care.utils.time_util import care_now
from care_razorpay import tasks
from tests.test_reconciliation import ReconciliationTestBase, _qr_event
from tests.test_scan_pay import QR_CODE_URL


def gateway_qr(qr_id, **fields):
    return {
        "id": qr_id,
        "image_url": f"https://rzp.io/{qr_id}.png",
        "created_at": 1_700_000_000,
        "payment_amount": 10000,
        "payments_amount_received": 0,
        "payments_count_received": 0,
        "status": "active",
        **fields,
    }


def paid_qr(qr_id, paise=10000):
    return gateway_qr(
        qr_id,
        status="closed",
        payments_amount_received=paise,
        payments_count_received=1,
    )


class QRCreateTestBase(ReconciliationTestBase):
    def setUp(self):
        super().setUp()
        patcher = patch("care_razorpay.api.viewsets.qr_code.razorpay_client")
        self.gateway = patcher.start()
        self.addCleanup(patcher.stop)
        # (gateway method, whether the invoice's create lock was held)
        self.calls = []

    def answer(self, invoice, **answers):
        """Set what each gateway method returns or raises, and watch the lock."""
        key = InvoiceLock(invoice).key

        def watched(method, value):
            def call(*args, **kwargs):
                self.calls.append((method, bool(cache.get(key))))
                if isinstance(value, Exception):
                    raise value
                return value

            return call

        for method, value in answers.items():
            getattr(self.gateway.qrcode, method).side_effect = watched(method, value)

    def make_qr(self, qr_id, invoice, **fields):
        return RazorpayQRCode.objects.create(
            **{
                "qr_id": qr_id,
                "invoice": invoice,
                "amount": invoice.total_gross,
                "image_url": f"https://rzp.io/{qr_id}.png",
                "usage": "single_use",
                **fields,
            }
        )

    def post(self, invoice, usage="single_use", fixed=True, **extra):
        body = {
            "invoice_id": str(invoice.external_id),
            "usage": usage,
            "is_amount_fixed": fixed,
            **extra,
        }
        return self.client.post(QR_CODE_URL, body, format="json")

    def qr_ids(self, invoice, **filters):
        return set(
            RazorpayQRCode.objects.filter(invoice=invoice, **filters).values_list(
                "qr_id", flat=True
            )
        )


class TestQRCreateReuse(QRCreateTestBase):
    def test_active_qr_for_the_same_usage_and_amount_is_returned(self):
        invoice = self.make_invoice("INV-QR-REUSE")
        self.make_qr("qr_live", invoice)
        self.answer(invoice, fetch=gateway_qr("qr_live"))

        response = self.post(invoice)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], "qr_live")
        self.assertEqual(self.calls, [("fetch", True)])
        self.assertEqual(self.qr_ids(invoice), {"qr_live"})

    def test_any_amount_qr_is_reused_only_for_an_any_amount_request(self):
        invoice = self.make_invoice("INV-QR-REUSE-ANY")
        self.make_qr("qr_any", invoice, amount=None, usage="multiple_use")
        self.answer(
            invoice,
            fetch=gateway_qr("qr_any", payment_amount=None),
            create=gateway_qr("qr_fixed"),
        )

        reused = self.post(invoice, usage="multiple_use", fixed=False)
        created = self.post(invoice, usage="multiple_use", fixed=True)

        self.assertEqual(reused.status_code, 200, reused.data)
        self.assertEqual(reused.data["id"], "qr_any")
        self.assertIsNone(reused.data["payment_amount"])
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["id"], "qr_fixed")
        self.assertEqual(self.calls, [("fetch", True), ("create", True)])

    def test_paid_qr_is_credited_and_returned_instead_of_replaced(self):
        # the webhook for the payment has not arrived when the cashier asks again
        invoice = self.make_invoice("INV-QR-PAID")
        record = self.make_qr("qr_paid", invoice)
        self.answer(
            invoice,
            fetch=paid_qr("qr_paid"),
            fetch_all_payments={
                "items": [
                    {"id": "pay_qr_paid", "amount": 10000, "status": "captured"},
                    {"id": "pay_qr_failed", "amount": 10000, "status": "failed"},
                ]
            },
        )

        response = self.post(invoice)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], "qr_paid")
        self.assertEqual(response.data["status"], "closed")
        self.assertEqual(response.data["payments_count_received"], 1)
        self.gateway.qrcode.create.assert_not_called()
        self.assertEqual(self.calls, [("fetch", True), ("fetch_all_payments", True)])
        credit = self.credits(invoice).get()
        self.assertEqual(credit.reference_number, "pay_qr_paid")
        self.assertEqual(credit.amount, Decimal(100))
        record.refresh_from_db()
        self.assertEqual(record.status, RazorpayQRCode.Status.CLOSED)
        self.assertEqual(record.payments_count, 1)
        self.assertEqual(record.captured_payments.get().reconciliation, credit)
        self.assertEqual(self.qr_ids(invoice), {"qr_paid"})

    def test_qr_that_is_still_collecting_is_credited_and_stays_active(self):
        # a multiple use QR code keeps collecting after its first payment
        invoice = self.make_invoice("INV-QR-PART")
        record = self.make_qr("qr_part", invoice, amount=None, usage="multiple_use")
        self.answer(
            invoice,
            fetch=gateway_qr(
                "qr_part",
                payment_amount=None,
                payments_amount_received=3000,
                payments_count_received=1,
            ),
            fetch_all_payments={
                "items": [{"id": "pay_part", "amount": 3000, "status": "captured"}]
            },
        )

        response = self.post(invoice, usage="multiple_use", fixed=False)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], "qr_part")
        self.assertEqual(self.credits(invoice).get().amount, Decimal(30))
        record.refresh_from_db()
        self.assertEqual(record.status, RazorpayQRCode.Status.ACTIVE)
        self.assertEqual(record.amount_received, Decimal(30))

    def test_closed_unpaid_qr_is_closed_locally_and_replaced(self):
        invoice = self.make_invoice("INV-QR-LAPSED")
        self.make_qr("qr_lapsed", invoice)
        self.answer(
            invoice,
            fetch=gateway_qr("qr_lapsed", status="closed"),
            create=gateway_qr("qr_next"),
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.post(invoice)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["id"], "qr_next")
        self.assertEqual(self.calls, [("fetch", True), ("create", True)])
        self.assertEqual(self.qr_ids(invoice, status="closed"), {"qr_lapsed"})
        self.assertEqual(self.qr_ids(invoice, status="active"), {"qr_next"})
        self.assertFalse(self.credits(invoice).exists())
        # closed at the gateway already, so there is nothing to retire
        self.queue_close.assert_not_called()

    def test_qr_for_another_amount_is_replaced_and_closed_after_commit(self):
        invoice = self.make_invoice("INV-QR-STALE")
        stale = self.make_qr("qr_stale", invoice)
        self.record_payment(invoice, 30, reference="cash")
        self.answer(invoice, create=gateway_qr("qr_fresh", payment_amount=7000))

        with self.captureOnCommitCallbacks() as callbacks:
            response = self.post(invoice)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["id"], "qr_fresh")
        # nothing is asked about the stale QR code while the lock is held
        self.assertEqual(self.calls, [("create", True)])
        self.assertEqual(
            self.gateway.qrcode.create.call_args.args[0]["payment_amount"], 7000
        )
        self.queue_close.assert_not_called()
        for callback in callbacks:
            callback()
        self.queue_close.assert_called_once_with(stale.pk)
        stale.refresh_from_db()
        self.assertEqual(stale.status, RazorpayQRCode.Status.ACTIVE)

    def test_other_active_qrs_are_retired_when_one_is_reused(self):
        # an earlier replacement whose close did not go through
        invoice = self.make_invoice("INV-QR-LEFTOVER")
        leftover = self.make_qr("qr_leftover", invoice, amount=Decimal(70))
        self.make_qr("qr_current", invoice)
        self.answer(invoice, fetch=gateway_qr("qr_current"))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.post(invoice)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], "qr_current")
        self.queue_close.assert_called_once_with(leftover.pk)

    def test_unanswered_check_of_the_current_qr_creates_nothing(self):
        # it may have been paid, so it is not replaced
        invoice = self.make_invoice("INV-QR-UNSURE")
        self.make_qr("qr_unsure", invoice)

        for error, expected in (
            (requests.exceptions.ReadTimeout("read timed out"), 503),
            (requests.exceptions.ConnectionError("connection reset"), 503),
            (ServerError("The server encountered an error"), 400),
            (GatewayError("The gateway request timed out"), 400),
        ):
            with self.subTest(error=type(error).__name__):
                self.answer(invoice, fetch=error)

                response = self.post(invoice)

                self.assertEqual(response.status_code, expected, response.data)
                self.gateway.qrcode.create.assert_not_called()
                self.assertEqual(self.qr_ids(invoice), {"qr_unsure"})
        self.queue_close.assert_not_called()

    def test_qr_razorpay_refuses_to_show_is_replaced_and_retired(self):
        # a row left by other keys; waiting for it would refuse every request
        invoice = self.make_invoice("INV-QR-UNSEEN")
        unseen = self.make_qr("qr_unseen", invoice)
        self.answer(
            invoice,
            fetch=BadRequestError("The id provided does not exist"),
            create=gateway_qr("qr_seen"),
        )

        with (
            self.assertLogs(qr_code_views.logger, level="WARNING") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.post(invoice)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["id"], "qr_seen")
        self.assertEqual(self.calls, [("fetch", True), ("create", True)])
        self.assertIn("qr_unseen", logs.output[0])
        # left active: closing it is what credits anything that was paid on it
        self.assertEqual(
            self.qr_ids(invoice, status="active"), {"qr_unseen", "qr_seen"}
        )
        self.queue_close.assert_called_once_with(unseen.pk)

        # the next request gets the new QR code instead of the same refusal
        self.answer(invoice, fetch=gateway_qr("qr_seen"))

        again = self.post(invoice)

        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(again.data["id"], "qr_seen")
        self.assertEqual(self.gateway.qrcode.fetch.call_args.args, ("qr_seen",))
        self.gateway.qrcode.create.assert_called_once()

    def test_refused_list_of_payments_creates_nothing(self):
        # Razorpay shows the QR code and counts a payment on it
        invoice = self.make_invoice("INV-QR-UNLISTABLE")
        self.make_qr("qr_unlistable", invoice)
        self.answer(
            invoice,
            fetch=paid_qr("qr_unlistable"),
            fetch_all_payments=BadRequestError("Payments cannot be listed"),
        )

        response = self.post(invoice)

        self.assertEqual(response.status_code, 400, response.data)
        self.gateway.qrcode.create.assert_not_called()
        self.assertEqual(self.qr_ids(invoice, status="active"), {"qr_unlistable"})

    def test_closed_qr_with_every_payment_recorded_is_replaced(self):
        # a multiple use QR code took part of the invoice and was closed afterwards
        invoice = self.make_invoice("INV-QR-SPENT")
        record = self.make_qr("qr_spent", invoice, amount=None, usage="multiple_use")
        dispatch_qr_code_event(_qr_event("qr_spent", "pay_spent", invoice, amount=4000))
        self.answer(
            invoice,
            fetch=gateway_qr(
                "qr_spent",
                payment_amount=None,
                status="closed",
                payments_amount_received=4000,
                payments_count_received=1,
            ),
            create=gateway_qr("qr_rest", payment_amount=None),
        )

        response = self.post(invoice, usage="multiple_use", fixed=False)

        # not the closed QR code as if it had just been paid
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["id"], "qr_rest")
        self.assertEqual(self.calls, [("fetch", True), ("create", True)])
        self.assertEqual(self.credits(invoice).get().reference_number, "pay_spent")
        record.refresh_from_db()
        self.assertEqual(record.status, RazorpayQRCode.Status.CLOSED)
        self.assertEqual(record.amount_received, Decimal(40))
        self.queue_close.assert_not_called()

    def test_closed_qr_with_a_payment_razorpay_has_not_listed_is_not_replaced(self):
        invoice = self.make_invoice("INV-QR-UNLISTED")
        self.make_qr("qr_unlisted", invoice)
        self.answer(
            invoice, fetch=paid_qr("qr_unlisted"), fetch_all_payments={"items": []}
        )

        response = self.post(invoice)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], "qr_unlisted")
        self.gateway.qrcode.create.assert_not_called()
        self.assertFalse(self.credits(invoice).exists())

    def test_collecting_qr_with_every_payment_recorded_is_returned_unasked(self):
        invoice = self.make_invoice("INV-QR-KNOWN")
        record = self.make_qr("qr_known", invoice, amount=None, usage="multiple_use")
        dispatch_qr_code_event(_qr_event("qr_known", "pay_known", invoice, amount=4000))
        self.answer(
            invoice,
            fetch=gateway_qr(
                "qr_known",
                payment_amount=None,
                payments_amount_received=4000,
                payments_count_received=1,
            ),
        )

        response = self.post(invoice, usage="multiple_use", fixed=False)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], "qr_known")
        self.assertEqual(self.calls, [("fetch", True)])
        self.assertEqual(self.credits(invoice).count(), 1)
        record.refresh_from_db()
        self.assertEqual(record.status, RazorpayQRCode.Status.ACTIVE)
        self.assertEqual(record.payments_count, 1)

    def test_qr_being_settled_elsewhere_is_not_replaced(self):
        invoice = self.make_invoice("INV-QR-SETTLING")
        self.make_qr("qr_settling", invoice)
        self.answer(
            invoice,
            fetch=paid_qr("qr_settling"),
            fetch_all_payments={
                "items": [{"id": "pay_settling", "amount": 10000, "status": "captured"}]
            },
        )

        with patch("care_razorpay.payments.lock_row", side_effect=ObjectLocked):
            response = self.post(invoice)

        self.assertEqual(response.status_code, 423, response.data)
        self.gateway.qrcode.create.assert_not_called()


class TestQRCreate(QRCreateTestBase):
    def test_any_amount_payload_omits_what_does_not_apply_and_serialises(self):
        invoice = self.make_invoice("INV-QR-ANY")
        answer = gateway_qr("qr_open_amount")
        del answer["payment_amount"]
        self.answer(invoice, create=answer)

        response = self.post(invoice, usage="multiple_use", fixed=False)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(response.data["payment_amount"])
        payload = self.gateway.qrcode.create.call_args.args[0]
        self.assertNotIn("payment_amount", payload)
        self.assertNotIn("close_by", payload)
        self.assertNotIn(None, payload.values())
        self.assertFalse(payload["fixed_amount"])
        self.assertEqual(payload["usage"], "multiple_use")
        record = RazorpayQRCode.objects.get(qr_id="qr_open_amount")
        self.assertIsNone(record.amount)
        self.assertEqual(record.usage, "multiple_use")

    def test_fixed_payload_carries_the_amount_the_closing_time_and_the_invoice(self):
        invoice = self.make_invoice("INV-QR-FIXED")
        closes_at = care_now() + timedelta(minutes=30)
        self.answer(
            invoice,
            create=gateway_qr("qr_fixed_close", close_by=int(closes_at.timestamp())),
        )

        response = self.post(invoice, closes_at=closes_at.isoformat())

        self.assertEqual(response.status_code, 201, response.data)
        payload = self.gateway.qrcode.create.call_args.args[0]
        self.assertEqual(payload["payment_amount"], 10000)
        self.assertEqual(payload["close_by"], int(closes_at.timestamp()))
        self.assertEqual(payload["notes"]["invoice_id"], str(invoice.external_id))
        self.assertEqual(payload["description"], "Consultation")

    def test_invoice_without_a_title_sends_no_description(self):
        invoice = self.make_invoice("INV-QR-UNTITLED")
        invoice.title = None
        invoice.save(update_fields=["title"])
        self.answer(invoice, create=gateway_qr("qr_untitled"))

        response = self.post(invoice)

        self.assertEqual(response.status_code, 201, response.data)
        payload = self.gateway.qrcode.create.call_args.args[0]
        self.assertNotIn("description", payload)
        self.assertEqual(payload["name"], f"Invoice {invoice.external_id}")

    def test_unreadable_answer_leaves_no_row_and_closes_the_qr(self):
        invoice = self.make_invoice("INV-QR-UNREADABLE")
        self.answer(invoice, create={"id": "qr_unreadable", "status": "active"})

        with self.assertLogs(qr_code_views.logger, level="ERROR"):
            response = self.post(invoice)

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("could not read", response.data["detail"])
        self.assertFalse(RazorpayQRCode.objects.filter(invoice=invoice).exists())
        self.assertEqual(self.gateway.qrcode.close.call_args.args, ("qr_unreadable",))

    def test_gateway_refusal_and_timeout_are_told_apart(self):
        invoice = self.make_invoice("INV-QR-REFUSED")

        for error, expected, detail in (
            (BadRequestError("QR codes are not enabled"), 400, "not enabled"),
            (requests.exceptions.ConnectTimeout("timed out"), 503, "slowly"),
        ):
            with self.subTest(error=type(error).__name__):
                self.answer(invoice, create=error)

                response = self.post(invoice)

                self.assertEqual(response.status_code, expected, response.data)
                self.assertIn(detail, response.data["detail"])
                self.assertFalse(
                    RazorpayQRCode.objects.filter(invoice=invoice).exists()
                )

    def test_invoice_whose_lock_is_held_is_refused(self):
        invoice = self.make_invoice("INV-QR-LOCKED")

        with InvoiceLock(invoice):
            response = self.post(invoice)

        self.assertEqual(response.status_code, 423, response.data)
        self.assertEqual(self.gateway.method_calls, [])


class TestQRCreateBudget(QRCreateTestBase):
    def test_at_most_two_gateway_calls_are_made_under_the_lock(self):
        payments_list = {
            "items": [{"id": "pay_budget", "amount": 10000, "status": "captured"}]
        }
        scenarios = {
            "nothing to reuse": ({}, {"create": gateway_qr("qr_b1")}),
            "reused": ({"qr_b2": {}}, {"fetch": gateway_qr("qr_b2")}),
            "paid": (
                {"qr_b3": {}},
                {"fetch": paid_qr("qr_b3"), "fetch_all_payments": payments_list},
            ),
            "closed unpaid": (
                {"qr_b4": {}},
                {
                    "fetch": gateway_qr("qr_b4", status="closed"),
                    "create": gateway_qr("qr_b5"),
                },
            ),
            "closed unpaid, then unreadable": (
                {"qr_b6": {}},
                {
                    "fetch": gateway_qr("qr_b6", status="closed"),
                    "create": {"id": "qr_b7"},
                    "close": {"id": "qr_b7", "status": "closed"},
                },
            ),
        }
        for number, (name, (rows, answers)) in enumerate(scenarios.items()):
            with self.subTest(scenario=name):
                invoice = self.make_invoice(f"INV-QR-BUDGET-{number}")
                for qr_id, fields in rows.items():
                    self.make_qr(qr_id, invoice, **fields)
                self.calls = []
                self.gateway.reset_mock(side_effect=True)
                self.answer(invoice, **answers)

                unreadable = "close" in answers
                with (
                    self.assertLogs(qr_code_views.logger, level="ERROR")
                    if unreadable
                    else nullcontext()
                ):
                    self.post(invoice)

                locked = [method for method, held in self.calls if held]
                self.assertEqual(locked, [m for m in answers if m != "close"])
                self.assertLessEqual(len(locked), 2)
                # the one call made after the lock is released
                self.assertEqual(
                    [method for method, held in self.calls if not held],
                    [m for m in answers if m == "close"],
                )

    def test_every_gateway_call_is_bounded_by_what_is_left_of_the_budget(self):
        invoice = self.make_invoice("INV-QR-TIMEOUTS")
        self.make_qr("qr_timeouts", invoice)
        self.answer(
            invoice,
            fetch=gateway_qr("qr_timeouts", status="closed"),
            create=gateway_qr("qr_timeouts_next"),
        )

        with patch.object(qr_code_views, "CREATE_BUDGET_SECONDS", 6):
            response = self.post(invoice)

        self.assertEqual(response.status_code, 201, response.data)
        for call in (self.gateway.qrcode.fetch, self.gateway.qrcode.create):
            connect, read = call.call_args.kwargs["timeout"]
            self.assertEqual(connect, 3)
            self.assertLessEqual(read, 6)
            self.assertGreater(read, 4)

    def test_default_timeouts_are_the_configured_ones(self):
        invoice = self.make_invoice("INV-QR-TIMEOUT-DEFAULT")
        self.answer(invoice, create=gateway_qr("qr_timeout_default"))

        self.post(invoice)

        self.assertEqual(self.gateway.qrcode.create.call_args.kwargs["timeout"], (3, 8))

    def test_spent_budget_answers_503_before_any_create(self):
        invoice = self.make_invoice("INV-QR-SLOW")
        self.make_qr("qr_slow", invoice)
        self.answer(invoice, fetch=gateway_qr("qr_slow", status="closed"))

        # under the four seconds a create needs, as after a slow first answer
        with patch.object(qr_code_views, "CREATE_BUDGET_SECONDS", 3):
            response = self.post(invoice)

        self.assertEqual(response.status_code, 503, response.data)
        self.assertEqual(response.data["detail"], "Razorpay is responding slowly")
        self.gateway.qrcode.create.assert_not_called()
        self.assertEqual(self.calls, [("fetch", True)])
        # what was learnt about the old QR code is kept
        self.assertEqual(self.qr_ids(invoice, status="closed"), {"qr_slow"})


class TestCloseStaleQR(QRCreateTestBase):
    def setUp(self):
        super().setUp()
        patcher = patch("care_razorpay.payments.razorpay_client")
        self.payments_gateway = patcher.start()
        self.addCleanup(patcher.stop)

    def test_closes_the_qr_and_credits_what_was_paid_meanwhile(self):
        invoice = self.make_invoice("INV-QR-RETIRE")
        stale = self.make_qr("qr_retire", invoice)
        self.record_payment(invoice, 100, reference="cash")
        self.payments_gateway.qrcode.fetch.return_value = paid_qr("qr_retire")
        self.payments_gateway.qrcode.fetch_all_payments.return_value = {
            "items": [{"id": "pay_retire", "amount": 10000, "status": "captured"}]
        }

        tasks.close_stale_qr(stale.pk)

        self.payments_gateway.qrcode.close.assert_called_once_with("qr_retire")
        stale.refresh_from_db()
        self.assertEqual(stale.status, RazorpayQRCode.Status.CLOSED)
        self.assertTrue(stale.needs_review)
        self.assertIn("exceeds the outstanding balance", stale.review_reason)
        captured = RazorpayCapturedPayment.objects.get(reference="pay_retire")
        self.assertEqual(captured.qr_code, stale)

    def test_qr_the_gateway_already_closed_is_closed_locally(self):
        invoice = self.make_invoice("INV-QR-RETIRE-CLOSED")
        stale = self.make_qr("qr_retire_closed", invoice)
        self.payments_gateway.qrcode.close.side_effect = BadRequestError(
            "QR code is already closed"
        )
        self.payments_gateway.qrcode.fetch.return_value = gateway_qr(
            "qr_retire_closed", status="closed"
        )
        self.payments_gateway.qrcode.fetch_all_payments.return_value = {"items": []}

        with self.assertLogs("care_razorpay.payments", level="WARNING"):
            tasks.close_stale_qr(stale.pk)

        stale.refresh_from_db()
        self.assertEqual(stale.status, RazorpayQRCode.Status.CLOSED)
        self.assertFalse(stale.needs_review)

    def test_unreachable_gateway_leaves_the_row_active_and_says_so(self):
        invoice = self.make_invoice("INV-QR-RETIRE-DOWN")
        stale = self.make_qr("qr_retire_down", invoice)
        self.payments_gateway.qrcode.close.side_effect = RuntimeError("gateway down")
        self.payments_gateway.qrcode.fetch.side_effect = RuntimeError("gateway down")

        with self.assertLogs("care_razorpay", level="WARNING") as logs:
            tasks.close_stale_qr(stale.pk)

        self.assertTrue(
            any(
                "qr_retire_down was replaced but could not be closed" in line
                for line in logs.output
            ),
            logs.output,
        )
        stale.refresh_from_db()
        self.assertEqual(stale.status, RazorpayQRCode.Status.ACTIVE)

    def test_qr_that_is_no_longer_active_is_left_alone(self):
        invoice = self.make_invoice("INV-QR-RETIRE-DONE")
        closed = self.make_qr(
            "qr_retire_done", invoice, status=RazorpayQRCode.Status.CLOSED
        )

        tasks.close_stale_qr(closed.pk)
        tasks.close_stale_qr(0)

        self.assertEqual(self.payments_gateway.method_calls, [])


class TestCreateQRCodeRequest(QRCreateTestBase):
    def payload(self, usage="single_use", **fields):
        return {
            "invoice_id": "5ad3fc40-3e68-4a5d-9c5c-0e0b3d0d6a11",
            "usage": usage,
            "is_amount_fixed": True,
            **fields,
        }

    def test_accepts_closing_time_at_least_two_minutes_ahead(self):
        closes_at = datetime.now(UTC) + timedelta(minutes=3)

        request = CreateQRCodeRequest.model_validate(
            self.payload(closes_at=closes_at.isoformat())
        )

        self.assertEqual(request.closes_at, closes_at)

    def test_rejects_closing_time_under_two_minutes_ahead(self):
        closes_at = datetime.now(UTC) + timedelta(seconds=90)

        with self.assertRaisesRegex(ValidationError, "at least 2 minutes"):
            CreateQRCodeRequest.model_validate(
                self.payload(closes_at=closes_at.isoformat())
            )

    def test_rejects_naive_closing_time(self):
        closes_at = datetime.now() + timedelta(hours=1)  # noqa: DTZ005

        with self.assertRaisesRegex(ValidationError, "timezone"):
            CreateQRCodeRequest.model_validate(
                self.payload(closes_at=closes_at.isoformat())
            )

    def test_rejects_closing_time_for_multiple_use(self):
        closes_at = datetime.now(UTC) + timedelta(hours=1)

        with self.assertRaisesRegex(ValidationError, "single use"):
            CreateQRCodeRequest.model_validate(
                self.payload(usage="multiple_use", closes_at=closes_at.isoformat())
            )
        CreateQRCodeRequest.model_validate(self.payload(usage="multiple_use"))

    def test_closing_time_for_multiple_use_is_a_400_before_the_gateway(self):
        invoice = self.make_invoice("INV-QR-CLOSE-MULTI")
        closes_at = care_now() + timedelta(hours=1)

        response = self.post(
            invoice, usage="multiple_use", closes_at=closes_at.isoformat()
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("single use", str(response.data))
        self.assertEqual(self.gateway.method_calls, [])

    def test_gateway_qr_without_a_fixed_amount_serialises(self):
        for answer in (
            gateway_qr("qr_null_amount", payment_amount=None),
            {
                k: v
                for k, v in gateway_qr("qr_no_amount").items()
                if k != "payment_amount"
            },
        ):
            with self.subTest(answer=answer["id"]):
                body = QRCode.model_validate(answer).model_dump()

                self.assertIsNone(body["payment_amount"])
                self.assertEqual(body["payments_amount_received"], 0)
        self.assertEqual(
            QRCode.model_validate(gateway_qr("qr_amount")).payment_amount, 100
        )
