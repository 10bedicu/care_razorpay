from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from abdm.models.payment_order import PaymentOrderStatus
from abdm.service.v3.payment_providers import create_payment_reconciliation
from care_razorpay.locks import (
    CREATE_NS,
    SETTLE_NS,
    RazorpayPaymentLock,
    advisory_xact_lock,
    lock_row,
)
from care_razorpay.models import (
    RazorpayCapturedPayment,
    RazorpayPayment,
    RazorpayQRCode,
    RazorpayWebhookEvent,
)
from care_razorpay.reconciliation import record_payment
from care_razorpay.settings import plugin_settings as settings
from care_razorpay.utils.razorpay import razorpay_client
from care_razorpay.webhooks import dispatch_payment_link_event, dispatch_qr_code_event
from django.core.cache import cache
from model_bakery import baker

from care.emr.models.invoice import Invoice
from care.emr.models.payment_reconciliation import PaymentReconciliation
from care.emr.resources.invoice.spec import InvoiceStatusOptions
from care.emr.resources.payment_reconciliation.spec import (
    PaymentReconciliationStatusOptions,
)
from care.utils.lock import ObjectLocked
from care.utils.time_util import care_now
from care_razorpay import abdm_compat, locks, payments, webhooks
from care_razorpay import provider as razorpay_provider
from tests.test_scan_pay import (
    PAYMENT_LINK_URL,
    QR_CODE_URL,
    WEBHOOK_URL,
    RazorpayTestBase,
    _paid_event,
)

ORDER_OPEN = "a scan-and-pay order is open for the invoice"


def _qr_event(qr_id, payment_id, invoice, amount=10000, **payment):
    return {
        "event": "qr_code.credited",
        "payload": {
            "payment": {"entity": {"id": payment_id, "amount": amount, **payment}},
            "qr_code": {
                "entity": {
                    "id": qr_id,
                    "notes": {"invoice_id": str(invoice.external_id)},
                }
            },
        },
    }


class ReconciliationTestBase(RazorpayTestBase):
    def setUp(self):
        super().setUp()
        for target in (
            "care_razorpay.reconciliation.rebalance_account_task.delay",
            "abdm.tasks.scan_pay.scan_pay_notify.delay",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client.force_authenticate(user=self.user)

    def make_link(self, link_id, invoice, **fields):
        return RazorpayPayment.objects.create(
            payment_link_id=link_id,
            invoice=invoice,
            amount=invoice.total_gross,
            **fields,
        )

    def make_qr(self, qr_id, invoice):
        return RazorpayQRCode.objects.create(
            qr_id=qr_id,
            invoice=invoice,
            amount=invoice.total_gross,
            image_url=f"https://rzp.io/{qr_id}.png",
            usage="single_use",
        )

    def credits(self, invoice):
        return PaymentReconciliation.objects.filter(target_invoice=invoice).order_by(
            "id"
        )


class TestRecordPayment(ReconciliationTestBase):
    def record(self, invoice, **fields):
        return record_payment(
            invoice,
            **{
                "reference": "pay_writer",
                "amount": Decimal(40),
                "channel": RazorpayCapturedPayment.Channel.PAYMENT_LINK,
                "note": "Paid.",
                **fields,
            },
        )

    def test_passes_the_callers_values_through(self):
        invoice = self.make_invoice("INV-WRITER")
        location = baker.make("emr.FacilityLocation", facility=self.facility)
        paid_at = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)

        with self.captureOnCommitCallbacks() as callbacks:
            recorded = self.record(
                invoice,
                channel=RazorpayCapturedPayment.Channel.POS,
                paid_at=paid_at,
                method="ccca",
                kind="deposit",
                created_by=self.user,
                location=location,
                authorization="AUTH42",
                extensions={"care_razorpay__pos": {"rrn": "123"}},
                schedule_rebalance=False,
            )

        reconciliation = PaymentReconciliation.objects.get(target_invoice=invoice)
        self.assertEqual(recorded.reconciliation, reconciliation)
        self.assertEqual(recorded.review_reasons, ())
        self.assertEqual(reconciliation.method, "ccca")
        self.assertEqual(reconciliation.kind, "deposit")
        self.assertEqual(reconciliation.created_by, self.user)
        self.assertEqual(reconciliation.updated_by, self.user)
        self.assertEqual(reconciliation.location, location)
        self.assertEqual(reconciliation.authorization, "AUTH42")
        self.assertEqual(
            reconciliation.extensions, {"care_razorpay__pos": {"rrn": "123"}}
        )
        self.assertEqual(reconciliation.payment_datetime, paid_at)
        self.assertEqual(reconciliation.reference_number, "pay_writer")
        self.assertEqual(reconciliation.amount, Decimal(40))
        self.assertEqual(reconciliation.tendered_amount, Decimal(40))
        self.assertEqual(reconciliation.returned_amount, Decimal(0))
        self.assertEqual(reconciliation.note, "Paid.")
        self.assertEqual(reconciliation.facility, self.facility)
        self.assertEqual(reconciliation.account, self.account)
        self.assertEqual(callbacks, [])
        captured = recorded.captured
        self.assertEqual(captured.channel, "pos")
        self.assertEqual(captured.reconciliation, reconciliation)
        self.assertEqual(captured.amount, Decimal(40))
        self.assertFalse(captured.needs_review)
        self.assertEqual(captured.transfer_status, "not_required")

    def test_link_and_qr_defaults_are_online_debit(self):
        invoice = self.make_invoice("INV-WRITER-DEFAULT")

        with self.captureOnCommitCallbacks() as callbacks:
            recorded = self.record(invoice)

        self.assertEqual(recorded.reconciliation.kind, "online")
        self.assertEqual(recorded.reconciliation.method, "debc")
        self.assertIsNone(recorded.reconciliation.created_by)
        self.assertEqual(recorded.reconciliation.extensions, {})
        self.assertEqual(len(callbacks), 1)

    def test_same_reference_or_alias_is_credited_once(self):
        invoice = self.make_invoice("INV-WRITER-ONCE")

        self.assertIsNotNone(self.record(invoice, reference="plink_once"))
        self.assertIsNone(self.record(invoice, reference="plink_once"))
        self.assertIsNone(
            self.record(invoice, reference="pay_once", aliases=("plink_once",))
        )
        self.assertEqual(self.credits(invoice).count(), 1)
        # another invoice may carry the same reference
        other = self.make_invoice("INV-WRITER-OTHER")
        self.assertIsNotNone(self.record(other, reference="plink_once"))

    def test_cancelled_reconciliation_is_not_credited_again(self):
        # recorded before the ledger existed, so its reference is the only guard
        invoice = self.make_invoice("INV-WRITER-CANCELLED")
        old = self.record_payment(invoice, 40, reference="pay_writer")
        old.status = PaymentReconciliationStatusOptions.cancelled.value
        old.save(update_fields=["status"])
        self.assertFalse(RazorpayCapturedPayment.objects.exists())

        self.assertIsNone(self.record(invoice))
        self.assertIsNone(
            self.record(invoice, reference="pay_other", aliases=("pay_writer",))
        )
        self.assertEqual(self.credits(invoice).get(), old)
        self.assertFalse(RazorpayCapturedPayment.objects.exists())

    def test_cancelled_reconciliation_in_the_ledger_is_not_credited_again(self):
        invoice = self.make_invoice("INV-WRITER-CANCELLED-LEDGER")
        self.record(invoice)
        PaymentReconciliation.objects.filter(target_invoice=invoice).update(
            status=PaymentReconciliationStatusOptions.cancelled.value
        )

        self.assertIsNone(self.record(invoice))
        self.assertEqual(self.credits(invoice).count(), 1)

    def test_ledger_refuses_a_reference_the_reconciliations_no_longer_show(self):
        invoice = self.make_invoice("INV-WRITER-LEDGER")
        self.record(invoice)
        # staff edited the reference on the reconciliation
        PaymentReconciliation.objects.filter(target_invoice=invoice).update(
            reference_number="edited"
        )

        self.assertIsNone(self.record(invoice))
        self.assertEqual(self.credits(invoice).count(), 1)
        # the refused insert must leave the transaction usable
        self.assertEqual(RazorpayCapturedPayment.objects.count(), 1)

    def test_requires_a_reference(self):
        with self.assertRaises(ValueError):
            self.record(self.make_invoice("INV-WRITER-NOREF"), reference="")

    def test_review_reasons_reach_the_note_and_the_ledger(self):
        invoice = self.make_invoice("INV-WRITER-REVIEW")
        self.record_payment(invoice, 70, reference="cash")
        Invoice.objects.filter(pk=invoice.pk).update(
            status=InvoiceStatusOptions.balanced.value
        )
        invoice.refresh_from_db()

        with self.assertLogs("care_razorpay.reconciliation", level="ERROR"):
            recorded = self.record(invoice, review_reasons=("settled late",))

        self.assertEqual(
            recorded.review_reasons,
            (
                "settled late",
                "amount 40.00 exceeds the outstanding balance of 30.00",
                "invoice is balanced, not issued",
            ),
        )
        self.assertEqual(
            recorded.reconciliation.note,
            "Paid. Needs review: settled late; "
            "amount 40.00 exceeds the outstanding balance of 30.00; "
            "invoice is balanced, not issued",
        )
        self.assertTrue(recorded.captured.needs_review)
        self.assertEqual(
            recorded.captured.review_reason.splitlines(), list(recorded.review_reasons)
        )

    def test_reason_the_caller_already_gave_is_not_repeated(self):
        invoice = self.make_invoice("INV-WRITER-REPEAT")
        Invoice.objects.filter(pk=invoice.pk).update(
            status=InvoiceStatusOptions.cancelled.value
        )
        invoice.refresh_from_db()
        reason = "invoice is cancelled, not issued"

        recorded = self.record(invoice, review_reasons=(reason, "settled late"))

        self.assertEqual(recorded.review_reasons, (reason, "settled late"))
        self.assertEqual(recorded.reconciliation.note.count(reason), 1)

    def test_transfer_is_marked_pending_only_when_enabled(self):
        invoice = self.make_invoice("INV-WRITER-TRANSFER")

        with patch.object(settings, "RAZORPAY_QR_TRANSFER_ENABLED", new=False):
            off = self.record(invoice, reference="pay_off", transfer=True)
        with patch.object(settings, "RAZORPAY_QR_TRANSFER_ENABLED", new=True):
            on = self.record(invoice, reference="pay_on", transfer=True)
            unasked = self.record(invoice, reference="pay_unasked")

        self.assertEqual(off.captured.transfer_status, "not_required")
        self.assertEqual(on.captured.transfer_status, "pending")
        self.assertEqual(unasked.captured.transfer_status, "not_required")


class TestLocks(ReconciliationTestBase):
    def test_advisory_keys_are_stable_signed_and_namespaced(self):
        key = locks._advisory_key(SETTLE_NS, 42)  # noqa: SLF001

        self.assertEqual(key, locks._advisory_key(SETTLE_NS, 42))  # noqa: SLF001
        self.assertNotEqual(key, locks._advisory_key(CREATE_NS, 42))  # noqa: SLF001
        self.assertNotEqual(key, locks._advisory_key(SETTLE_NS, 43))  # noqa: SLF001
        self.assertTrue(-(2**63) <= key < 2**63)

    def test_advisory_lock_is_reentrant_in_one_transaction(self):
        advisory_xact_lock(SETTLE_NS, 7)
        advisory_xact_lock(SETTLE_NS, 7)

    def test_lock_row_returns_the_committed_row(self):
        payment = self.make_link("plink_lock_row", self.make_invoice("INV-LOCK-ROW"))
        RazorpayPayment.objects.filter(pk=payment.pk).update(reference="pay_seen")

        locked = lock_row(RazorpayPayment.objects, payment.pk)

        self.assertEqual(locked.reference, "pay_seen")


class TestAbdmCompat(ReconciliationTestBase):
    def test_without_the_abdm_plug_nothing_is_blocked(self):
        invoice = self.make_order("plink_compat").invoice

        self.assertTrue(abdm_compat.scan_pay_order_open(invoice))
        self.assertIs(abdm_compat.scan_pay_provider(), razorpay_provider)
        with patch.object(abdm_compat.apps, "is_installed", return_value=False):
            self.assertFalse(abdm_compat.scan_pay_order_open(invoice))
            self.assertIsNone(abdm_compat.scan_pay_blocked_message(invoice))
            self.assertIsNone(abdm_compat.scan_pay_provider())
            with abdm_compat.allow_scan_pay_mutation():
                pass

    def test_without_the_abdm_plug_an_unknown_link_is_credited_from_its_notes(self):
        invoice = self.make_invoice("INV-NO-ABDM")

        with patch.object(abdm_compat.apps, "is_installed", return_value=False):
            response = dispatch_payment_link_event(
                _paid_event("plink_no_abdm", invoice_id=invoice.external_id)
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.credits(invoice).get().reference_number, "pay_test")

    def test_closed_order_blocks_nothing(self):
        order = self.make_order("plink_compat_closed")
        order.status = PaymentOrderStatus.EXPIRED
        order.save(update_fields=["status"])

        self.assertFalse(abdm_compat.scan_pay_order_open(order.invoice))
        self.assertIsNone(abdm_compat.scan_pay_blocked_message(order.invoice))


class TestOpenScanPayOrder(ReconciliationTestBase):
    """A payment that landed is recorded even while ABDM holds the invoice."""

    def setUp(self):
        super().setUp()
        self.order = self.make_order("plink_abdm_open")
        self.invoice = self.order.invoice

    def assert_recorded_for_review(self, reference):
        reconciliation = self.credits(self.invoice).get()
        self.assertEqual(reconciliation.reference_number, reference)
        self.assertIn(f"Needs review: {ORDER_OPEN}", reconciliation.note)
        captured = RazorpayCapturedPayment.objects.get(reference=reference)
        self.assertTrue(captured.needs_review)
        self.assertEqual(captured.reconciliation, reconciliation)
        return reconciliation

    def test_link_payment_is_recorded_and_flagged(self):
        payment = self.make_link("plink_own", self.invoice)

        response = dispatch_payment_link_event(
            _paid_event("plink_own", payment_id="pay_own")
        )

        self.assertEqual(response.status_code, 200)
        self.assert_recorded_for_review("pay_own")
        payment.refresh_from_db()
        self.assertEqual(payment.status, RazorpayPayment.Status.PAID)
        self.assertTrue(payment.needs_review)
        self.assertEqual(payment.review_reason, ORDER_OPEN)
        # ABDM sees the payment and closes its order
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, PaymentOrderStatus.SUCCESS)
        self.assertEqual(self.order.transaction_id, "pay_own")

    def test_partial_payment_on_the_scan_pay_link_is_recorded_and_flagged(self):
        event = _paid_event(
            "plink_abdm_open",
            payment_id="pay_part",
            amount=4000,
            invoice_id=self.invoice.external_id,
        )
        event["event"] = "payment_link.partially_paid"

        response = dispatch_payment_link_event(event)

        self.assertEqual(response.status_code, 200)
        reconciliation = self.assert_recorded_for_review("pay_part")
        self.assertEqual(reconciliation.amount, Decimal(40))

    def test_qr_webhook_payment_is_recorded_and_flagged(self):
        record = self.make_qr("qr_abdm_open", self.invoice)

        response = dispatch_qr_code_event(
            _qr_event("qr_abdm_open", "pay_qr_hook", self.invoice, amount=2550)
        )

        self.assertEqual(response.status_code, 200)
        self.assert_recorded_for_review("pay_qr_hook")
        record.refresh_from_db()
        self.assertTrue(record.needs_review)
        self.assertEqual(record.review_reason, ORDER_OPEN)

    @patch("care_razorpay.payments.razorpay_client")
    def test_qr_refresh_payment_is_recorded_and_flagged(self, mock_client):
        self.make_qr("qr_abdm_refresh", self.invoice)
        mock_client.qrcode.fetch.return_value = {
            "id": "qr_abdm_refresh",
            "image_url": "https://rzp.io/qr_abdm_refresh.png",
            "created_at": 1_700_000_000,
            "payment_amount": 10000,
            "payments_amount_received": 2550,
            "payments_count_received": 1,
            "status": "active",
        }
        mock_client.qrcode.fetch_all_payments.return_value = {
            "items": [{"id": "pay_qr_poll", "amount": 2550, "status": "captured"}]
        }

        response = self.client.post(f"{QR_CODE_URL}qr_abdm_refresh/refresh/")

        self.assertEqual(response.status_code, 200, response.data)
        self.assert_recorded_for_review("pay_qr_poll")
        self.assertTrue(response.data["qr_code"]["needs_review"])
        self.assertEqual(response.data["qr_code"]["review_reason"], ORDER_OPEN)

    @patch("care_razorpay.api.authentication.razorpay_client")
    def test_webhook_for_an_order_being_settled_elsewhere_is_replayed(self, _client):
        event = _paid_event(
            "plink_abdm_open",
            payment_id="pay_abdm_busy",
            invoice_id=self.invoice.external_id,
        )

        with (
            patch("care_razorpay.provider.lock_row", side_effect=ObjectLocked),
            self.assertLogs("care_razorpay.webhooks", level="ERROR"),
        ):
            response = self.client.post(
                WEBHOOK_URL,
                event,
                format="json",
                headers={
                    "X-Razorpay-Signature": "sig",
                    "X-Razorpay-Event-Id": "evt_abdm_busy",
                },
            )

        self.assertEqual(response.status_code, 500)
        self.assertFalse(self.credits(self.invoice).exists())
        stored = RazorpayWebhookEvent.objects.get()
        self.assertEqual(stored.status, RazorpayWebhookEvent.Status.FAILED)

        self.assertEqual(webhooks.replay_failed(), 1)

        credit = self.credits(self.invoice).get()
        self.assertEqual(credit.reference_number, "pay_abdm_busy")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, PaymentOrderStatus.SUCCESS)

    @patch("care_razorpay.payments.razorpay_client")
    def test_order_being_settled_elsewhere_is_left_to_that_writer(self, mock_client):
        # whatever Razorpay says about the link; ABDM's poll and check retry
        for status in ("paid", "cancelled", "expired", "created"):
            with self.subTest(status=status):
                mock_client.payment_link.fetch.return_value = {
                    "id": "plink_abdm_open",
                    "status": status,
                    "amount_paid": 10000,
                }

                with (
                    patch("care_razorpay.provider.lock_row", side_effect=ObjectLocked),
                    self.assertRaises(ObjectLocked),
                ):
                    razorpay_provider.RazorpayProvider().reconcile_order(self.order)

                self.assertFalse(self.credits(self.invoice).exists())
                self.order.refresh_from_db()
                self.assertEqual(
                    self.order.status, PaymentOrderStatus.PAYMENT_INITIATED
                )
                self.invoice.refresh_from_db()
                self.assertEqual(self.invoice.status, InvoiceStatusOptions.issued.value)

    @patch("care_razorpay.api.viewsets.qr_code.razorpay_client")
    @patch("care_razorpay.payments.razorpay_client")
    def test_new_link_or_qr_is_refused(self, mock_client, mock_qr_client):
        link = self.client.post(
            PAYMENT_LINK_URL,
            {"invoice_id": str(self.invoice.external_id)},
            format="json",
        )
        qr = self.client.post(
            QR_CODE_URL,
            {
                "invoice_id": str(self.invoice.external_id),
                "usage": "single_use",
                "is_amount_fixed": True,
            },
            format="json",
        )

        for response in (link, qr):
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn("active payment link", str(response.data))
        mock_client.payment_link.create.assert_not_called()
        mock_qr_client.qrcode.create.assert_not_called()
        self.assertFalse(RazorpayPayment.objects.exists())
        self.assertFalse(RazorpayQRCode.objects.exists())


class TestClosedScanPayOrder(ReconciliationTestBase):
    """A scan-and-pay link paid after its order was already closed."""

    def setUp(self):
        super().setUp()
        self.order = self.make_order("plink_abdm_closed")
        self.invoice = self.order.invoice

    def pay_scan_pay_link(self, payment_id="pay_abdm"):
        return dispatch_payment_link_event(
            _paid_event(
                "plink_abdm_closed",
                payment_id=payment_id,
                invoice_id=self.invoice.external_id,
            )
        )

    def close_order_with_another_link(self):
        self.make_link("plink_other", self.invoice)
        dispatch_payment_link_event(_paid_event("plink_other", payment_id="pay_other"))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, PaymentOrderStatus.SUCCESS)

    def test_second_payment_is_recorded_for_review(self):
        self.close_order_with_another_link()

        with self.assertLogs("care_razorpay.reconciliation", level="ERROR"):
            response = self.pay_scan_pay_link()
        replay = self.pay_scan_pay_link()

        self.assertEqual((response.status_code, replay.status_code), (200, 200))
        first, second = self.credits(self.invoice)
        self.assertEqual(first.reference_number, "pay_other")
        self.assertEqual(second.reference_number, "pay_abdm")
        self.assertEqual(second.amount, Decimal(100))
        self.assertIn(razorpay_provider.ORDER_ALREADY_CLOSED, second.note)
        self.assertIn("exceeds the outstanding balance of 0.00", second.note)
        captured = RazorpayCapturedPayment.objects.get(reference="pay_abdm")
        self.assertTrue(captured.needs_review)
        self.assertEqual(captured.channel, "payment_link")

    def test_payment_already_recorded_under_the_link_id_is_not_repeated(self):
        self.close_order_with_another_link()
        self.pay_scan_pay_link(payment_id=None)

        self.pay_scan_pay_link()

        self.assertEqual(
            [credit.reference_number for credit in self.credits(self.invoice)],
            ["pay_other", "plink_abdm_closed"],
        )

    def test_orders_own_payment_recorded_by_hand_is_not_repeated(self):
        # staff confirmed the payment before the webhook, under another reference
        create_payment_reconciliation(
            self.order, "UTR-123", created_by=self.user, note="Confirmed manually."
        )

        response = self.pay_scan_pay_link()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.credits(self.invoice).get().reference_number, "UTR-123")

    def test_second_payment_without_an_amount_is_logged_not_recorded(self):
        self.close_order_with_another_link()

        with self.assertLogs("care_razorpay.provider", level="ERROR"):
            razorpay_provider.apply_scan_pay_status(
                self.order, "paid", reference="pay_abdm", amount=None
            )

        self.assertEqual(self.credits(self.invoice).count(), 1)


class TestLinkSettlement(ReconciliationTestBase):
    def test_over_collection_flags_the_link_and_the_note(self):
        invoice = self.make_invoice("INV-OVER-LINK")
        payment = self.make_link("plink_over", invoice)
        self.record_payment(invoice, 60, reference="cash")

        dispatch_payment_link_event(_paid_event("plink_over", payment_id="pay_over"))

        reason = "amount 100.00 exceeds the outstanding balance of 40.00"
        payment.refresh_from_db()
        self.assertEqual(payment.status, RazorpayPayment.Status.PAID)
        self.assertTrue(payment.needs_review)
        self.assertEqual(payment.review_reason, reason)
        reconciliation = PaymentReconciliation.objects.get(reference_number="pay_over")
        self.assertEqual(
            reconciliation.note,
            f"Payment made via Razorpay's payment link. Needs review: {reason}",
        )

    def test_reasons_are_joined_and_never_repeated_on_the_row(self):
        invoice = self.make_invoice("INV-OVER-LATE")
        payment = self.make_link(
            "plink_late_over", invoice, status=RazorpayPayment.Status.EXPIRED
        )
        self.record_payment(invoice, 60, reference="cash")
        event = _paid_event("plink_late_over", payment_id="pay_late_over")

        dispatch_payment_link_event(event)
        dispatch_payment_link_event(event)

        payment.refresh_from_db()
        self.assertEqual(
            payment.review_reason.splitlines(),
            [
                "settled from status expired",
                "amount 100.00 exceeds the outstanding balance of 40.00",
            ],
        )
        reconciliation = PaymentReconciliation.objects.get(
            reference_number="pay_late_over"
        )
        self.assertTrue(
            reconciliation.note.endswith(
                "Needs review: settled from status expired; "
                "amount 100.00 exceeds the outstanding balance of 40.00"
            )
        )

    @patch("care_razorpay.payments.razorpay_client")
    def test_payments_settled_together_keep_their_own_reasons(self, mock_client):
        invoice = self.make_invoice("INV-TOGETHER")
        payment = self.make_link("plink_together", invoice)
        mock_client.payment_link.fetch.return_value = {
            "id": "plink_together",
            "status": "paid",
            "payments": [
                {"id": "pay_one", "amount": 6000, "status": "captured"},
                {"id": "pay_two", "amount": 6000, "status": "captured"},
            ],
        }

        payments.check_gateway(payment)
        payments.check_gateway(payment)

        one, two = self.credits(invoice)
        self.assertEqual(one.note, payments.PAYMENT_LINK_NOTE)
        self.assertIn(
            "Needs review: amount 60.00 exceeds the outstanding balance of 40.00",
            two.note,
        )
        payment.refresh_from_db()
        self.assertEqual(
            payment.review_reason,
            "amount 60.00 exceeds the outstanding balance of 40.00",
        )
        self.assertEqual(
            list(payment.captured_payments.values_list("reference", flat=True)),
            ["pay_one", "pay_two"],
        )

    def test_cancelled_reconciliation_is_not_credited_again(self):
        invoice = self.make_invoice("INV-CANCELLED-PAY")
        self.make_link("plink_cancelled_pay", invoice)
        event = _paid_event("plink_cancelled_pay", payment_id="pay_cancelled")
        dispatch_payment_link_event(event)
        PaymentReconciliation.objects.filter(target_invoice=invoice).update(
            status=PaymentReconciliationStatusOptions.cancelled.value
        )
        RazorpayPayment.objects.filter(invoice=invoice).update(
            status=RazorpayPayment.Status.CREATED
        )

        dispatch_payment_link_event(event)

        self.assertEqual(self.credits(invoice).count(), 1)

    @patch("care_razorpay.payments.razorpay_client")
    def test_paid_link_stays_open_when_its_payments_cannot_be_listed(self, mock_client):
        invoice = self.make_invoice("INV-UNLISTED")
        payment = self.make_link(
            "plink_unlisted",
            invoice,
            status=RazorpayPayment.Status.PARTIALLY_PAID,
            reference="pay_first",
        )
        mock_client.payment_link.fetch.return_value = {
            "id": "plink_unlisted",
            "status": "paid",
            "order_id": "order_unlisted",
        }
        mock_client.order.payments.side_effect = RuntimeError("gateway down")

        payments.check_gateway(payment)

        payment.refresh_from_db()
        self.assertEqual(payment.status, RazorpayPayment.Status.PARTIALLY_PAID)
        self.assertFalse(self.credits(invoice).exists())

        # once the gateway lists the remainder it is recorded and the link closes
        mock_client.order.payments.side_effect = None
        mock_client.order.payments.return_value = {
            "items": [
                {"id": "pay_first", "amount": 4000, "status": "captured"},
                {"id": "pay_rest", "amount": 6000, "status": "captured"},
            ]
        }
        self.record_payment(invoice, 40, reference="pay_first")

        payments.check_gateway(payment)

        payment.refresh_from_db()
        self.assertEqual(payment.status, RazorpayPayment.Status.PAID)
        self.assertEqual(
            [credit.reference_number for credit in self.credits(invoice)],
            ["pay_first", "pay_rest"],
        )

    @patch("care_razorpay.payments.razorpay_client")
    def test_expiry_is_not_written_past_a_settlement_in_progress(self, mock_client):
        payment = self.make_link("plink_expiry_lock", self.make_invoice("INV-EXP-LOCK"))
        mock_client.payment_link.fetch.return_value = {
            "id": "plink_expiry_lock",
            "status": "created",
            "expire_by": int((care_now() + timedelta(hours=2)).timestamp()),
        }

        with RazorpayPaymentLock(payment):
            payments.poll_pending_payments()

        payment.refresh_from_db()
        self.assertIsNone(payment.expires_at)
        self.assertIsNone(cache.get(payments.backoff_key(payment)))


class TestPollIsolation(ReconciliationTestBase):
    @patch("care_razorpay.payments.razorpay_client")
    def test_one_failing_row_backs_off_and_the_rest_are_polled(self, mock_client):
        broken = self.make_link("plink_broken", self.make_invoice("INV-BROKEN"))
        healthy = self.make_link("plink_healthy", self.make_invoice("INV-HEALTHY"))
        RazorpayPayment.objects.filter(pk=broken.pk).update(
            created_date=care_now() - timedelta(minutes=5)
        )
        mock_client.payment_link.fetch.side_effect = lambda link_id: {
            "id": link_id,
            "status": "paid",
            "amount_paid": 10000,
        }
        settle = payments._settle_from_link  # noqa: SLF001

        def settle_or_fail(payment, link, *, final):
            if payment.pk == broken.pk:
                raise RuntimeError("cannot settle")
            return settle(payment, link, final=final)

        with (
            patch.object(payments, "_settle_from_link", settle_or_fail),
            self.assertLogs("care_razorpay.payments", level="ERROR") as logs,
        ):
            payments.poll_pending_payments()
            payments.poll_pending_payments()

        self.assertIn("plink_broken", logs.output[0])
        broken.refresh_from_db()
        healthy.refresh_from_db()
        self.assertEqual(broken.status, RazorpayPayment.Status.CREATED)
        self.assertEqual(healthy.status, RazorpayPayment.Status.PAID)
        self.assertTrue(cache.get(payments.backoff_key(broken)))
        self.assertIsNone(cache.get(payments.backoff_key(healthy)))
        # the oldest row is polled first, and only once while it backs off
        self.assertEqual(
            [call.args[0] for call in mock_client.payment_link.fetch.call_args_list],
            ["plink_broken", "plink_healthy"],
        )


class TestWebhookGuards(ReconciliationTestBase):
    def test_legacy_payment_without_an_id_is_ignored(self):
        invoice = self.make_invoice("INV-NO-PAY-ID")
        event = _paid_event("plink_no_pay_id", invoice_id=invoice.external_id)
        del event["payload"]["payment"]["entity"]["id"]

        response = dispatch_payment_link_event(event)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Payment id missing")
        self.assertFalse(self.credits(invoice).exists())

    def test_qr_payment_without_an_id_is_ignored(self):
        invoice = self.make_invoice("INV-QR-NO-PAY-ID")
        event = _qr_event("qr_no_pay_id", None, invoice)

        response = dispatch_qr_code_event(event)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["detail"], "Payment id missing")
        self.assertFalse(self.credits(invoice).exists())

    @patch("care_razorpay.api.authentication.razorpay_client")
    def test_event_without_a_payment_id_is_kept_as_ignored(self, _client):
        invoice = self.make_invoice("INV-NO-PAY-ID-HTTP")
        event = _paid_event("plink_no_pay_id_http", invoice_id=invoice.external_id)
        del event["payload"]["payment"]["entity"]["id"]

        response = self.client.post(
            WEBHOOK_URL,
            event,
            format="json",
            headers={
                "X-Razorpay-Signature": "sig",
                "X-Razorpay-Event-Id": "evt_no_pay_id",
            },
        )

        self.assertEqual(response.status_code, 400)
        stored = RazorpayWebhookEvent.objects.get()
        self.assertEqual(stored.status, RazorpayWebhookEvent.Status.IGNORED)
        self.assertIn("Payment id missing", stored.error_message)

    def test_legacy_path_does_not_repeat_a_credit_made_under_the_link_id(self):
        invoice = self.make_invoice("INV-LEGACY-ALIAS")
        self.record_payment(invoice, 100, reference="plink_legacy_alias")

        response = dispatch_payment_link_event(
            _paid_event(
                "plink_legacy_alias",
                payment_id="pay_legacy_alias",
                invoice_id=invoice.external_id,
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.credits(invoice).count(), 1)

    def test_qr_payment_for_a_code_care_has_no_row_for_is_credited(self):
        invoice = self.make_invoice("INV-QR-ORPHAN")

        response = dispatch_qr_code_event(
            _qr_event("qr_orphan", "pay_orphan", invoice, status="captured")
        )

        self.assertEqual(response.status_code, 200)
        captured = RazorpayCapturedPayment.objects.get(reference="pay_orphan")
        self.assertEqual(captured.channel, "qr_code")
        self.assertIsNone(captured.qr_code)
        self.assertEqual(captured.reconciliation, self.credits(invoice).get())

    def test_qr_payment_that_failed_is_not_credited(self):
        invoice = self.make_invoice("INV-QR-FAILED")

        response = dispatch_qr_code_event(
            _qr_event("qr_failed", "pay_failed", invoice, status="failed")
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.credits(invoice).exists())

    @patch("care_razorpay.payments.razorpay_client")
    def test_qr_check_does_not_credit_a_cancelled_payment_from_before_the_ledger(
        self, mock_client
    ):
        # Razorpay lists every payment of the QR code on each check
        invoice = self.make_invoice("INV-QR-CANCELLED-OLD")
        self.make_qr("qr_cancelled_old", invoice)
        old = self.record_payment(invoice, 100, reference="pay_qr_old")
        old.status = PaymentReconciliationStatusOptions.cancelled.value
        old.save(update_fields=["status"])
        mock_client.qrcode.fetch.return_value = {
            "id": "qr_cancelled_old",
            "image_url": "https://rzp.io/qr_cancelled_old.png",
            "created_at": 1_700_000_000,
            "payment_amount": 10000,
            "payments_amount_received": 10000,
            "payments_count_received": 1,
            "status": "closed",
        }
        mock_client.qrcode.fetch_all_payments.return_value = {
            "items": [{"id": "pay_qr_old", "amount": 10000, "status": "captured"}]
        }

        response = self.client.post(f"{QR_CODE_URL}qr_cancelled_old/refresh/")
        hook = dispatch_qr_code_event(
            _qr_event("qr_cancelled_old", "pay_qr_old", invoice)
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(hook.status_code, 200)
        self.assertEqual(self.credits(invoice).get(), old)
        self.assertFalse(RazorpayCapturedPayment.objects.exists())

    def test_over_collection_flags_the_qr_record(self):
        invoice = self.make_invoice("INV-OVER-QR")
        record = self.make_qr("qr_over", invoice)
        self.record_payment(invoice, 60, reference="cash")

        dispatch_qr_code_event(_qr_event("qr_over", "pay_qr_over", invoice))

        reason = "amount 100.00 exceeds the outstanding balance of 40.00"
        record.refresh_from_db()
        self.assertTrue(record.needs_review)
        self.assertEqual(record.review_reason, reason)
        reconciliation = PaymentReconciliation.objects.get(
            reference_number="pay_qr_over"
        )
        self.assertEqual(
            reconciliation.note,
            f"Payment made via Razorpay's QR code. Needs review: {reason}",
        )
        self.assertEqual(record.captured_payments.get().reconciliation, reconciliation)


class TestLinkCreate(ReconciliationTestBase):
    def link(self, link_id, amount=10000):
        return {
            "id": link_id,
            "short_url": f"https://rzp.io/{link_id}",
            "created_at": 1_700_000_000,
            "amount": amount,
            "amount_paid": 0,
            "status": "created",
            "expire_by": int((care_now() + timedelta(hours=1)).timestamp()),
        }

    @patch("care_razorpay.payments.razorpay_client")
    def test_stale_link_being_settled_does_not_undo_its_replacement(self, mock_client):
        invoice = self.make_invoice("INV-SUPERSEDE-LOCKED")
        old = self.make_link(
            "plink_stale", invoice, expires_at=care_now() + timedelta(hours=1)
        )
        self.record_payment(invoice, 30, reference="cash")
        mock_client.payment_link.create.return_value = self.link("plink_fresh", 7000)

        with RazorpayPaymentLock(old):
            response = self.client.post(
                PAYMENT_LINK_URL,
                {"invoice_id": str(invoice.external_id)},
                format="json",
            )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["id"], "plink_fresh")
        fresh = RazorpayPayment.objects.get(payment_link_id="plink_fresh")
        self.assertEqual(fresh.amount, Decimal("70.00"))
        old.refresh_from_db()
        self.assertEqual(old.status, RazorpayPayment.Status.CREATED)


class TestGatewayTimeout(ReconciliationTestBase):
    @patch("requests.Session.request")
    def test_sdk_calls_are_bounded(self, mock_request):
        mock_request.return_value.status_code = 200
        mock_request.return_value.json.return_value = {"id": "plink_timeout"}

        razorpay_client.payment_link.fetch("plink_timeout")
        razorpay_client.payment_link.fetch("plink_timeout", timeout=(3, 2))

        default, explicit = mock_request.call_args_list
        self.assertEqual(
            default.kwargs["timeout"], (3, settings.RAZORPAY_REQUEST_TIMEOUT)
        )
        self.assertEqual(explicit.kwargs["timeout"], (3, 2))
        self.assertEqual(settings.RAZORPAY_REQUEST_TIMEOUT, 8)
