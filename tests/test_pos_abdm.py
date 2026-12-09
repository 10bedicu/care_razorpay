"""POS beside an open ABDM scan-and-pay order (only with the ABDM plug)."""

from decimal import Decimal
from unittest import skipUnless
from unittest.mock import patch

from care_razorpay.models import RazorpayCapturedPayment, RazorpayPOSPayment
from care_razorpay.utils import ezetap
from django.apps import apps
from model_bakery import baker

from care.emr.models.payment_reconciliation import PaymentReconciliation
from care.utils.time_util import care_now
from care_razorpay import pos
from tests.pos_base import FAKE_REQUEST_ID, FAKE_TXN_ID, PosTestBase, result

ORDER_OPEN = "a scan-and-pay order is open for the invoice"


@skipUnless(apps.is_installed("abdm"), "the ABDM plug is not installed")
class TestPOSWithScanAndPay(PosTestBase):
    def setUp(self):
        from abdm.models import AbhaNumber, HealthFacility, PaymentOrder
        from abdm.models.payment_order import PaymentOrderStatus
        from abdm.service.helper import uuid
        from abdm.utils import user as abdm_user

        # the user ABDM remembers may belong to another test's data
        abdm_user.ABDM_USER = None
        super().setUp()
        self.configure_pos()
        patcher = patch("abdm.tasks.scan_pay.scan_pay_notify.delay")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(pos, "rebalance_account_task")
        patcher.start()
        self.addCleanup(patcher.stop)

        self.invoice = self.make_invoice("INV-ABDM", Decimal(100))
        self.terminal = self.make_terminal()
        self.order = PaymentOrder.objects.create(
            open_order_request_id=uuid(),
            abha_number=baker.make(
                AbhaNumber, patient=self.patient, abha_number="91123456789012"
            ),
            health_facility=baker.make(
                HealthFacility, facility=self.facility, hf_id="POS_HIP"
            ),
            invoice=self.invoice,
            order_number=self.invoice.number,
            payment_link_id="plink_abdm_pos",
            provider="razorpay",
            status=PaymentOrderStatus.PAYMENT_INITIATED,
            amount=self.invoice.total_gross,
        )
        self.paid_status = PaymentOrderStatus.SUCCESS

    def test_no_payment_is_started_while_the_order_is_open(self):
        with (
            patch.object(ezetap, "push", side_effect=AssertionError("pushed")),
            self.assertRaises(pos.POSError) as caught,
        ):
            pos.create(self.user, self.invoice, self.terminal)

        self.assertEqual(caught.exception.code, pos.ABDM_ORDER_OPEN)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertTrue(
            str(caught.exception.detail).startswith(
                "Invoice has an active payment link"
            )
        )
        self.assertFalse(RazorpayPOSPayment.objects.exists())
        self.assertEqual(pos.blocked_code(self.invoice), pos.ABDM_ORDER_OPEN)

    def test_a_payment_that_landed_is_recorded_and_flagged(self):
        # pushed before the order was opened
        row = self.make_pos_payment(
            self.invoice,
            self.terminal,
            status=RazorpayPOSPayment.Status.PUSHED,
            p2p_request_id=FAKE_REQUEST_ID,
            pushed_at=care_now(),
        )
        paid = result(
            ezetap.PAID,
            txn_id=FAKE_TXN_ID,
            amount=Decimal(100),
            message_code="P2P_DEVICE_TXN_DONE",
            request_id=FAKE_REQUEST_ID,
            currency="INR",
            payment_mode="CARD",
            card_type="DEBIT",
        )

        with patch.object(ezetap, "status", return_value=paid):
            row = pos.refresh(row.pk)

        self.assertEqual(row.status, RazorpayPOSPayment.Status.PAID)
        self.assertIn(ORDER_OPEN, row.review_reason.splitlines())
        reconciliation = PaymentReconciliation.objects.get(target_invoice=self.invoice)
        self.assertEqual(row.reconciliation, reconciliation)
        self.assertIn(f"Needs review: {ORDER_OPEN}", reconciliation.note)
        self.assertTrue(RazorpayCapturedPayment.objects.get().needs_review)
        # ABDM sees the payment and closes its order
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, self.paid_status)
        self.assertEqual(self.order.transaction_id, FAKE_TXN_ID)
