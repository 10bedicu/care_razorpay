"""Settlement races that only exist once requests are atomic.

Each test lets one writer finish its work, holds it before its request commits,
and then sends a second writer at the same money. TestCase cannot show these:
it never commits, and it runs everything on one connection.
"""

from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from decimal import Decimal
from functools import wraps
from threading import Event
from unittest.mock import patch

from abdm.models import AbhaNumber, HealthFacility, PaymentOrder
from abdm.models.payment_order import PaymentOrderStatus
from abdm.service.helper import uuid
from abdm.utils import user as abdm_user
from care_razorpay.api.viewsets.payment_link import PaymentLinkViewSet
from care_razorpay.api.viewsets.qr_code import QRCodeViewSet
from care_razorpay.api.viewsets.webhook import WebhookViewSet
from care_razorpay.locks import ADVISORY_RETRY_SECONDS, SETTLE_NS, advisory_xact_lock
from care_razorpay.models import (
    RazorpayAccount,
    RazorpayPayment,
    RazorpayQRCode,
    RazorpayWebhookEvent,
)
from care_razorpay.reconciliation import SETTLE_LOCK_ATTEMPTS
from django.db import close_old_connections, connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from model_bakery import baker
from rest_framework.test import APIClient

from care.emr.models.account import Account
from care.emr.models.invoice import Invoice
from care.emr.models.payment_reconciliation import PaymentReconciliation
from care.emr.resources.account.sync_items import rebalance_account_task
from care.emr.resources.invoice.spec import InvoiceStatusOptions
from care.utils.lock import ObjectLocked
from care_razorpay import payments, reconciliation, webhooks
from care_razorpay import provider as razorpay_provider

PAYMENT_LINK_URL = "/api/care_razorpay/payment_link/"
QR_CODE_URL = "/api/care_razorpay/qr_code/"
LINK_WEBHOOK_URL = "/api/care_razorpay/webhook/payment_link/"
QR_WEBHOOK_URL = "/api/care_razorpay/webhook/qr_code/"

# long enough for a writer that fails fast, short enough to keep the suite quick
SECOND_WRITER_WAIT = 3
# how long a writer waits for the invoice's settle lock before it gives up
SETTLE_LOCK_PATIENCE = SETTLE_LOCK_ATTEMPTS * ADVISORY_RETRY_SECONDS


class Gate:
    """Holds the first caller after its work is done, until released."""

    def __init__(self):
        self.reached = Event()
        self.release = Event()

    def hold_after(self, function):
        @wraps(function)
        def held(*args, **kwargs):
            result = function(*args, **kwargs)
            if not self.reached.is_set():
                self.reached.set()
                self.release.wait(timeout=20)
            return result

        return held


def gateway_link(link_id, **fields):
    return {
        "id": link_id,
        "short_url": f"https://rzp.io/{link_id}",
        "created_at": 1_700_000_000,
        "amount": 10000,
        "amount_paid": 0,
        "status": "created",
        **fields,
    }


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


def link_paid_event(link_id, payment_id, invoice=None):
    notes = {"invoice_id": str(invoice.external_id)} if invoice else {}
    return {
        "event": "payment_link.paid",
        "payload": {
            "payment": {
                "entity": {
                    "id": payment_id,
                    "amount": 10000,
                    "created_at": 1_700_000_000,
                }
            },
            "payment_link": {"entity": {"id": link_id, "notes": notes}},
        },
    }


def qr_credited_event(qr_id, payment_id, invoice):
    return {
        "event": "qr_code.credited",
        "payload": {
            "payment": {
                "entity": {
                    "id": payment_id,
                    "amount": 10000,
                    "created_at": 1_700_000_000,
                }
            },
            "qr_code": {
                "entity": {
                    "id": qr_id,
                    "status": "closed",
                    "payments_amount_received": 10000,
                    "payments_count_received": 1,
                    "notes": {"invoice_id": str(invoice.external_id)},
                }
            },
        },
    }


@skipUnlessDBFeature("has_select_for_update_nowait", "has_select_for_no_key_update")
class SettlementConcurrencyTests(TransactionTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        database_settings = connections["default"].settings_dict
        original_atomic_requests = database_settings["ATOMIC_REQUESTS"]
        database_settings["ATOMIC_REQUESTS"] = True
        cls.addClassCleanup(
            database_settings.__setitem__, "ATOMIC_REQUESTS", original_atomic_requests
        )

    def setUp(self):
        # the user ABDM remembers went with the last test's tables
        abdm_user.ABDM_USER = None
        self.user = baker.make("users.User", is_superuser=True)
        self.facility = baker.make("facility.Facility", created_by=self.user)
        self.patient = baker.make("emr.Patient", phone_number="+919999999999")
        self.account = baker.make(
            Account,
            facility=self.facility,
            patient=self.patient,
            status="active",
            billing_status="open",
        )
        baker.make(RazorpayAccount, facility=self.facility, account_id="acc_test")
        for patcher in (
            patch.object(rebalance_account_task, "delay"),
            patch("care_razorpay.tasks.create_qr_transfer.delay"),
            patch("care_razorpay.tasks.close_stale_qr.delay"),
            patch("abdm.tasks.scan_pay.scan_pay_notify.delay"),
            patch("care_razorpay.api.authentication.razorpay_client"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_invoice(self, number):
        return baker.make(
            Invoice,
            facility=self.facility,
            patient=self.patient,
            account=self.account,
            status=InvoiceStatusOptions.issued.value,
            total_gross=Decimal(100),
            number=number,
            title="Consultation",
        )

    def make_link(self, link_id, invoice):
        return RazorpayPayment.objects.create(
            payment_link_id=link_id, invoice=invoice, amount=invoice.total_gross
        )

    def make_qr(self, qr_id, invoice):
        return RazorpayQRCode.objects.create(
            qr_id=qr_id,
            invoice=invoice,
            amount=invoice.total_gross,
            image_url=f"https://rzp.io/{qr_id}.png",
            usage="single_use",
        )

    def make_order(self, link_id, invoice):
        return PaymentOrder.objects.create(
            open_order_request_id=uuid(),
            abha_number=baker.make(
                AbhaNumber, patient=self.patient, abha_number="91123456789012"
            ),
            health_facility=baker.make(
                HealthFacility, facility=self.facility, hf_id="RACE_HIP"
            ),
            invoice=invoice,
            order_number=invoice.number,
            payment_link_id=link_id,
            provider="razorpay",
            status=PaymentOrderStatus.PAYMENT_INITIATED,
            amount=invoice.total_gross,
        )

    def in_another_connection(self, operation):
        close_old_connections()
        try:
            return operation()
        finally:
            connections["default"].close()

    def post(self, url, data=None):
        client = APIClient()
        client.force_authenticate(user=self.user)
        response = client.post(url, data, format="json")
        return response.status_code, getattr(response, "data", None)

    def deliver(self, url, data, event_id):
        response = APIClient().post(
            url,
            data,
            format="json",
            headers={"X-Razorpay-Signature": "sig", "X-Razorpay-Event-Id": event_id},
        )
        return response.status_code, getattr(response, "data", None)

    def credits(self, invoice):
        return sorted(
            PaymentReconciliation.objects.filter(target_invoice=invoice).values_list(
                "reference_number", flat=True
            )
        )

    def assert_uncommitted(self, invoice):
        """The held writer has credited the invoice and no one else can see it yet.

        If its request had committed, the second writer would only meet finished
        work, which the code handled before any of these locks existed.
        """
        self.assertEqual(self.credits(invoice), [], "the first writer has committed")

    def assert_holds_settle_lock(self, invoice):
        """The held writer keeps other channels away from the invoice's balance."""
        with transaction.atomic(), self.assertRaises(ObjectLocked):
            advisory_xact_lock(SETTLE_NS, invoice.pk)

    def assert_refused(self, future):
        """The second writer was turned away at once, not made to wait."""
        try:
            future.result(timeout=SECOND_WRITER_WAIT)
        except ObjectLocked:
            return
        except FutureTimeoutError:
            self.fail("the second writer waited for the first to commit")
        self.fail("the second writer was let through")

    def waited(self, future, timeout=SECOND_WRITER_WAIT) -> bool:
        """Whether the second writer was still running after ``timeout`` seconds."""
        try:
            future.result(timeout=timeout)
        except FutureTimeoutError:
            return True
        return False

    def test_poll_cannot_credit_while_refresh_is_uncommitted(self):
        # no payment ids from the gateway, so both writers use the link id
        invoice = self.make_invoice("INV-RACE-POLL")
        self.make_link("plink_race_poll", invoice)
        gate = Gate()

        with (
            patch("care_razorpay.payments.razorpay_client") as gateway,
            patch.object(
                payments, "record_payment", wraps=payments.record_payment
            ) as writer,
            patch.object(
                PaymentLinkViewSet,
                "refresh",
                gate.hold_after(PaymentLinkViewSet.refresh),
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            gateway.payment_link.fetch.return_value = gateway_link(
                "plink_race_poll", status="paid", amount_paid=10000
            )
            refresh = executor.submit(
                self.in_another_connection,
                lambda: self.post(f"{PAYMENT_LINK_URL}plink_race_poll/refresh/"),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assert_uncommitted(invoice)
                poll = executor.submit(
                    self.in_another_connection, payments.poll_pending_payments
                )
                poll_waited = self.waited(poll)
            finally:
                gate.release.set()
            response_status, data = refresh.result(timeout=20)
            poll.result(timeout=20)

        self.assertEqual(response_status, 200, data)
        self.assertEqual(self.credits(invoice), ["plink_race_poll"])
        self.assertFalse(poll_waited, "the poll waited on the uncommitted refresh")
        # the poll was turned away at the link's row, before the writer
        self.assertEqual(writer.call_count, 1)
        payment = RazorpayPayment.objects.get(payment_link_id="plink_race_poll")
        self.assertEqual(payment.status, RazorpayPayment.Status.PAID)

    def test_lump_sum_poll_cannot_credit_past_an_uncommitted_payment_id(self):
        # The webhook credits the payment id. The poll is shown no payment ids,
        # so it would credit the amount paid under the link id: two references,
        # which neither the settle lock nor the ledger can tell are one payment.
        # Only the lock on the link's row keeps the poll out.
        invoice = self.make_invoice("INV-RACE-MIXED")
        self.make_link("plink_race_mixed", invoice)
        gate = Gate()

        with (
            patch("care_razorpay.payments.razorpay_client") as gateway,
            patch.object(
                payments, "record_payment", wraps=payments.record_payment
            ) as writer,
            patch.object(
                WebhookViewSet,
                "payment_link",
                gate.hold_after(WebhookViewSet.payment_link),
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            gateway.payment_link.fetch.return_value = gateway_link(
                "plink_race_mixed", status="paid", amount_paid=10000
            )
            delivery = executor.submit(
                self.in_another_connection,
                lambda: self.deliver(
                    LINK_WEBHOOK_URL,
                    link_paid_event("plink_race_mixed", "pay_race_mixed"),
                    "evt_race_mixed",
                ),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assert_uncommitted(invoice)
                poll = executor.submit(
                    self.in_another_connection, payments.poll_pending_payments
                )
                poll_waited = self.waited(poll)
            finally:
                gate.release.set()
            response_status, data = delivery.result(timeout=20)
            poll.result(timeout=20)

        self.assertEqual(response_status, 200, data)
        self.assertFalse(poll_waited, "the poll waited on the uncommitted webhook")
        self.assertEqual(self.credits(invoice), ["pay_race_mixed"])
        self.assertEqual(writer.call_count, 1)

    def test_payment_id_cannot_be_credited_past_an_uncommitted_lump_sum(self):
        # the same two references, arriving the other way round
        invoice = self.make_invoice("INV-RACE-LUMP")
        self.make_link("plink_race_lump", invoice)
        gate = Gate()

        with (
            patch("care_razorpay.payments.razorpay_client") as gateway,
            patch.object(
                payments, "record_payment", wraps=payments.record_payment
            ) as writer,
            patch.object(
                PaymentLinkViewSet,
                "refresh",
                gate.hold_after(PaymentLinkViewSet.refresh),
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            gateway.payment_link.fetch.return_value = gateway_link(
                "plink_race_lump", status="paid", amount_paid=10000
            )
            refresh = executor.submit(
                self.in_another_connection,
                lambda: self.post(f"{PAYMENT_LINK_URL}plink_race_lump/refresh/"),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assert_uncommitted(invoice)
                delivery = executor.submit(
                    self.in_another_connection,
                    lambda: self.deliver(
                        LINK_WEBHOOK_URL,
                        link_paid_event("plink_race_lump", "pay_race_lump"),
                        "evt_race_lump",
                    ),
                )
                delivery_waited = self.waited(delivery)
            finally:
                gate.release.set()
            refresh_status, refresh_data = refresh.result(timeout=20)
            delivery_status, delivery_data = delivery.result(timeout=20)
            # the webhook that was turned away finds the link paid
            webhooks.replay_failed()

        self.assertEqual(refresh_status, 200, refresh_data)
        self.assertFalse(delivery_waited, "the webhook waited on the uncommitted check")
        self.assertEqual(delivery_status, 500, delivery_data)
        self.assertEqual(self.credits(invoice), ["plink_race_lump"])
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(
            RazorpayWebhookEvent.objects.get(event_id="evt_race_lump").status,
            RazorpayWebhookEvent.Status.PROCESSED,
        )

    def test_link_cannot_be_retired_while_its_settlement_is_uncommitted(self):
        # expiring, cancelling and replacing a link all write the status that
        # the settlement is about to commit
        invoice = self.make_invoice("INV-RACE-RETIRE")
        link = self.make_link("plink_race_retire", invoice)
        gate = Gate()

        with (
            patch.object(
                WebhookViewSet,
                "payment_link",
                gate.hold_after(WebhookViewSet.payment_link),
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            delivery = executor.submit(
                self.in_another_connection,
                lambda: self.deliver(
                    LINK_WEBHOOK_URL,
                    link_paid_event("plink_race_retire", "pay_race_retire"),
                    "evt_race_retire",
                ),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assert_uncommitted(invoice)
                retire = executor.submit(
                    self.in_another_connection, lambda: payments.supersede(link)
                )
                # a wait here would end in the paid status being overwritten
                self.assert_refused(retire)
            finally:
                gate.release.set()
            response_status, data = delivery.result(timeout=20)

        self.assertEqual(response_status, 200, data)
        self.assertEqual(self.credits(invoice), ["pay_race_retire"])
        self.assertFalse(payments.supersede(link))
        link.refresh_from_db()
        self.assertEqual(link.status, RazorpayPayment.Status.PAID)

    def test_scan_pay_poll_cannot_credit_while_webhook_is_uncommitted(self):
        # ABDM records the payment of its own order; this plug only gets it there
        invoice = self.make_invoice("INV-RACE-ABDM")
        order = self.make_order("plink_race_abdm", invoice)
        scan_pay = razorpay_provider.RazorpayProvider()
        gate = Gate()

        with (
            patch("care_razorpay.payments.razorpay_client") as gateway,
            patch.object(
                WebhookViewSet,
                "payment_link",
                gate.hold_after(WebhookViewSet.payment_link),
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            # no payment ids, so ABDM's poll settles under the link id
            gateway.payment_link.fetch.return_value = gateway_link(
                "plink_race_abdm", status="paid", amount_paid=10000
            )
            delivery = executor.submit(
                self.in_another_connection,
                lambda: self.deliver(
                    LINK_WEBHOOK_URL,
                    link_paid_event("plink_race_abdm", "pay_race_abdm"),
                    "evt_race_abdm",
                ),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assert_uncommitted(invoice)
                poll = executor.submit(
                    self.in_another_connection, lambda: scan_pay.reconcile_order(order)
                )
                # ABDM's poll and its status check both come back after this
                self.assert_refused(poll)
            finally:
                gate.release.set()
            response_status, data = delivery.result(timeout=20)
            # the order the poll was given is the one it read before the webhook
            scan_pay.reconcile_order(order)

        self.assertEqual(response_status, 200, data)
        self.assertEqual(self.credits(invoice), ["pay_race_abdm"])
        order.refresh_from_db()
        self.assertEqual(order.status, PaymentOrderStatus.SUCCESS)
        self.assertEqual(order.transaction_id, "pay_race_abdm")

    def test_replay_cannot_credit_while_webhook_is_uncommitted(self):
        invoice = self.make_invoice("INV-RACE-REPLAY")
        self.make_link("plink_race_replay", invoice)
        data = link_paid_event("plink_race_replay", "pay_race_replay")
        # an earlier delivery failed; Razorpay retries it while the replay task runs
        RazorpayWebhookEvent.objects.create(
            event_id="evt_race_replay",
            kind=RazorpayWebhookEvent.Kind.PAYMENT_LINK,
            event=data["event"],
            payload=data,
            status=RazorpayWebhookEvent.Status.FAILED,
            attempts=1,
        )
        gate = Gate()

        with (
            patch.object(
                payments, "record_payment", wraps=payments.record_payment
            ) as writer,
            patch.object(
                WebhookViewSet,
                "payment_link",
                gate.hold_after(WebhookViewSet.payment_link),
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            delivery = executor.submit(
                self.in_another_connection,
                lambda: self.deliver(LINK_WEBHOOK_URL, data, "evt_race_replay"),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assert_uncommitted(invoice)
                replay = executor.submit(
                    self.in_another_connection, webhooks.replay_failed
                )
                # it waits: both writers update the one stored event
                self.waited(replay)
            finally:
                gate.release.set()
            response_status, response_data = delivery.result(timeout=20)
            replay.result(timeout=20)
            self.assertEqual(self.credits(invoice), ["pay_race_replay"])
            # whatever the losing replay left behind, the next one settles it
            webhooks.replay_failed()

        self.assertEqual(response_status, 200, response_data)
        self.assertEqual(self.credits(invoice), ["pay_race_replay"])
        # neither replay got past the link's row to the writer
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(
            RazorpayWebhookEvent.objects.get(event_id="evt_race_replay").status,
            RazorpayWebhookEvent.Status.PROCESSED,
        )

    def test_qr_refresh_and_webhook_credit_once_across_commit(self):
        invoice = self.make_invoice("INV-RACE-QR")
        self.make_qr("qr_race", invoice)
        data = qr_credited_event("qr_race", "pay_race_qr", invoice)
        gate = Gate()

        with (
            patch("care_razorpay.payments.razorpay_client") as gateway,
            patch.object(
                QRCodeViewSet, "refresh", gate.hold_after(QRCodeViewSet.refresh)
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            gateway.qrcode.fetch.return_value = {
                "id": "qr_race",
                "image_url": "https://rzp.io/qr_race.png",
                "created_at": 1_700_000_000,
                "payment_amount": 10000,
                "payments_amount_received": 10000,
                "payments_count_received": 1,
                "status": "closed",
            }
            gateway.qrcode.fetch_all_payments.return_value = {
                "items": [{"id": "pay_race_qr", "amount": 10000, "status": "captured"}]
            }
            refresh = executor.submit(
                self.in_another_connection,
                lambda: self.post(f"{QR_CODE_URL}qr_race/refresh/"),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assert_uncommitted(invoice)
                delivery = executor.submit(
                    self.in_another_connection,
                    lambda: self.deliver(QR_WEBHOOK_URL, data, "evt_race_qr"),
                )
                delivery_waited = self.waited(delivery)
            finally:
                gate.release.set()
            response_status, response_data = refresh.result(timeout=20)
            delivery_status, delivery_data = delivery.result(timeout=20)

        self.assertEqual(response_status, 200, response_data)
        self.assertFalse(delivery_waited, "the webhook waited on the uncommitted check")
        self.assertEqual(delivery_status, 500, delivery_data)
        self.assertEqual(self.credits(invoice), ["pay_race_qr"])
        # the webhook that lost the race is replayed after the refresh committed
        webhooks.replay_failed()
        self.assertEqual(self.credits(invoice), ["pay_race_qr"])
        self.assertEqual(
            RazorpayWebhookEvent.objects.get(event_id="evt_race_qr").status,
            RazorpayWebhookEvent.Status.PROCESSED,
        )
        record = RazorpayQRCode.objects.get(qr_id="qr_race")
        self.assertEqual(record.status, RazorpayQRCode.Status.CLOSED)

    def test_legacy_notes_concurrent_events_credit_once(self):
        # a link CARE has no row for is credited through the invoice id in its notes
        invoice = self.make_invoice("INV-RACE-LEGACY")
        data = link_paid_event("plink_race_legacy", "pay_race_legacy", invoice)
        gate = Gate()

        with (
            patch.object(
                WebhookViewSet,
                "payment_link",
                gate.hold_after(WebhookViewSet.payment_link),
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(
                self.in_another_connection,
                lambda: self.deliver(LINK_WEBHOOK_URL, data, "evt_race_legacy_1"),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assert_uncommitted(invoice)
                second = executor.submit(
                    self.in_another_connection,
                    lambda: self.deliver(LINK_WEBHOOK_URL, data, "evt_race_legacy_2"),
                )
                # There is no row of this link to be refused at, so the second
                # delivery gives up on the invoice's settle lock by itself.
                second_waited = self.waited(
                    second, SETTLE_LOCK_PATIENCE + SECOND_WRITER_WAIT
                )
            finally:
                gate.release.set()
            response_status, response_data = first.result(timeout=20)
            second_status, second_data = second.result(timeout=20)

        self.assertEqual(response_status, 200, response_data)
        self.assertFalse(second_waited, "the second delivery waited for the first")
        self.assertEqual(second_status, 500, second_data)
        self.assertEqual(self.credits(invoice), ["pay_race_legacy"])
        webhooks.replay_failed()
        self.assertEqual(self.credits(invoice), ["pay_race_legacy"])
        self.assertEqual(
            set(RazorpayWebhookEvent.objects.values_list("status", flat=True)),
            {RazorpayWebhookEvent.Status.PROCESSED},
        )

    def test_concurrent_link_creates_make_one_gateway_link(self):
        invoice = self.make_invoice("INV-RACE-CREATE")
        body = {"invoice_id": str(invoice.external_id)}
        gate = Gate()

        with (
            patch("care_razorpay.payments.razorpay_client") as gateway,
            patch.object(
                PaymentLinkViewSet, "create", gate.hold_after(PaymentLinkViewSet.create)
            ),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            gateway.payment_link.create.side_effect = [
                gateway_link("plink_race_first"),
                gateway_link("plink_race_second"),
            ]
            first = executor.submit(
                self.in_another_connection, lambda: self.post(PAYMENT_LINK_URL, body)
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assertFalse(
                    RazorpayPayment.objects.filter(invoice=invoice).exists(),
                    "the first create has committed",
                )
                second_status, second_data = self.post(PAYMENT_LINK_URL, body)
            finally:
                gate.release.set()
            first_status, first_data = first.result(timeout=20)
            created = gateway.payment_link.create.call_count

        self.assertEqual(first_status, 201, first_data)
        self.assertEqual(second_status, 423, second_data)
        self.assertEqual(created, 1)
        self.assertEqual(
            list(
                RazorpayPayment.objects.filter(invoice=invoice).values_list(
                    "payment_link_id", flat=True
                )
            ),
            ["plink_race_first"],
        )

    def test_concurrent_qr_creates_make_one_gateway_qr(self):
        invoice = self.make_invoice("INV-RACE-QR-CREATE")
        body = {
            "invoice_id": str(invoice.external_id),
            "usage": "single_use",
            "is_amount_fixed": True,
        }
        gate = Gate()

        with (
            patch("care_razorpay.api.viewsets.qr_code.razorpay_client") as gateway,
            patch.object(
                QRCodeViewSet, "create", gate.hold_after(QRCodeViewSet.create)
            ),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            gateway.qrcode.create.side_effect = [
                gateway_qr("qr_race_first"),
                gateway_qr("qr_race_second"),
            ]
            first = executor.submit(
                self.in_another_connection, lambda: self.post(QR_CODE_URL, body)
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assertFalse(
                    RazorpayQRCode.objects.filter(invoice=invoice).exists(),
                    "the first create has committed",
                )
                second_status, second_data = self.post(QR_CODE_URL, body)
            finally:
                gate.release.set()
            first_status, first_data = first.result(timeout=20)
            created = gateway.qrcode.create.call_count

        self.assertEqual(first_status, 201, first_data)
        self.assertEqual(second_status, 423, second_data)
        self.assertEqual(created, 1)
        self.assertEqual(
            list(
                RazorpayQRCode.objects.filter(invoice=invoice).values_list(
                    "qr_id", flat=True
                )
            ),
            ["qr_race_first"],
        )

    def test_two_channels_settling_together_flag_over_collection(self):
        # the patient pays the link and the QR code for the same invoice at once
        invoice = self.make_invoice("INV-RACE-TWO")
        self.make_link("plink_race_two", invoice)
        self.make_qr("qr_race_two", invoice)
        gate = Gate()
        qr_at_settle_lock = Event()
        settle_lock = reconciliation.advisory_xact_lock

        def watched_settle_lock(*args, **kwargs):
            # the link's writer took the lock before it reached the gate
            if gate.reached.is_set():
                qr_at_settle_lock.set()
            return settle_lock(*args, **kwargs)

        with (
            patch.object(reconciliation, "advisory_xact_lock", watched_settle_lock),
            patch.object(
                WebhookViewSet,
                "payment_link",
                gate.hold_after(WebhookViewSet.payment_link),
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            link = executor.submit(
                self.in_another_connection,
                lambda: self.deliver(
                    LINK_WEBHOOK_URL,
                    link_paid_event("plink_race_two", "pay_race_link"),
                    "evt_race_two_link",
                ),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assert_uncommitted(invoice)
                self.assert_holds_settle_lock(invoice)
                qr = executor.submit(
                    self.in_another_connection,
                    lambda: self.deliver(
                        QR_WEBHOOK_URL,
                        qr_credited_event("qr_race_two", "pay_race_qr_two", invoice),
                        "evt_race_two_qr",
                    ),
                )
                # released only once the second channel is at the lock the first
                # one holds; it gets in when the first has committed
                self.assertTrue(qr_at_settle_lock.wait(timeout=10))
                self.assertFalse(qr.done())
            finally:
                gate.release.set()
            link_status, link_data = link.result(timeout=20)
            qr_status, qr_data = qr.result(timeout=20)

        self.assertEqual(link_status, 200, link_data)
        self.assertEqual(qr_status, 200, qr_data)
        self.assertEqual(self.credits(invoice), ["pay_race_link", "pay_race_qr_two"])
        first = PaymentReconciliation.objects.get(reference_number="pay_race_link")
        second = PaymentReconciliation.objects.get(reference_number="pay_race_qr_two")
        self.assertNotIn("Needs review", first.note)
        self.assertIn("Needs review", second.note)
        record = RazorpayQRCode.objects.get(qr_id="qr_race_two")
        self.assertTrue(record.needs_review)
        self.assertIn("outstanding", record.review_reason)
