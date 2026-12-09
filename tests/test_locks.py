"""The database locks, checked across two real connections."""

import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event

from care_razorpay.locks import CREATE_NS, SETTLE_NS, advisory_xact_lock, lock_row
from care_razorpay.models import RazorpayPayment
from django.db import close_old_connections, connections, transaction
from django.db.transaction import TransactionManagementError
from django.test import TransactionTestCase, skipUnlessDBFeature
from model_bakery import baker

from care.emr.models.invoice import Invoice
from care.utils.lock import ObjectLocked


@skipUnlessDBFeature("has_select_for_update_nowait", "has_select_for_no_key_update")
class DatabaseLockTests(TransactionTestCase):
    def setUp(self):
        user = baker.make("users.User")
        facility = baker.make("facility.Facility", created_by=user)
        patient = baker.make("emr.Patient")
        account = baker.make("emr.Account", facility=facility, patient=patient)
        invoice = baker.make(
            Invoice,
            facility=facility,
            patient=patient,
            account=account,
            total_gross=Decimal(100),
        )
        self.payment = RazorpayPayment.objects.create(
            payment_link_id="plink_locks", invoice=invoice, amount=Decimal(100)
        )

    def in_another_connection(self, operation):
        close_old_connections()
        try:
            return operation()
        finally:
            connections["default"].close()

    def test_locks_need_a_transaction(self):
        with self.assertRaises(TransactionManagementError):
            lock_row(RazorpayPayment.objects, self.payment.pk)
        with self.assertRaises(TransactionManagementError):
            advisory_xact_lock(SETTLE_NS, self.payment.invoice_id)

    def test_locks_are_held_until_the_holder_commits(self):
        invoice_id = self.payment.invoice_id
        holding = Event()
        release = Event()

        def hold():
            with transaction.atomic():
                # taken inside a savepoint, as nested settlement code does
                with transaction.atomic():
                    lock_row(RazorpayPayment.objects, self.payment.pk)
                    advisory_xact_lock(SETTLE_NS, invoice_id)
                holding.set()
                release.wait(timeout=20)

        with ThreadPoolExecutor(max_workers=1) as executor:
            holder = executor.submit(self.in_another_connection, hold)
            try:
                self.assertTrue(holding.wait(timeout=10))
                with transaction.atomic():
                    with self.assertRaises(ObjectLocked):
                        lock_row(RazorpayPayment.objects, self.payment.pk)
                    # a refused lock leaves the transaction usable
                    self.assertTrue(
                        RazorpayPayment.objects.filter(pk=self.payment.pk).exists()
                    )
                    started = time.monotonic()
                    with self.assertRaises(ObjectLocked):
                        advisory_xact_lock(SETTLE_NS, invoice_id, attempts=3)
                    self.assertGreaterEqual(time.monotonic() - started, 0.2)
                    # other namespaces and other objects are not affected
                    advisory_xact_lock(CREATE_NS, invoice_id)
                    advisory_xact_lock(SETTLE_NS, invoice_id + 1)
            finally:
                release.set()
            holder.result(timeout=20)

        with transaction.atomic():
            lock_row(RazorpayPayment.objects, self.payment.pk)
            advisory_xact_lock(SETTLE_NS, invoice_id)

    def test_waiting_writer_gets_the_lock_once_the_holder_commits(self):
        invoice_id = self.payment.invoice_id
        holding = Event()
        release = Event()

        def hold():
            with transaction.atomic():
                advisory_xact_lock(SETTLE_NS, invoice_id)
                holding.set()
                release.wait(timeout=20)

        def wait_for_it():
            with transaction.atomic():
                advisory_xact_lock(SETTLE_NS, invoice_id, attempts=50)

        with ThreadPoolExecutor(max_workers=2) as executor:
            holder = executor.submit(self.in_another_connection, hold)
            try:
                self.assertTrue(holding.wait(timeout=10))
                waiter = executor.submit(self.in_another_connection, wait_for_it)
                time.sleep(0.3)
                self.assertFalse(waiter.done())
            finally:
                release.set()
            holder.result(timeout=20)
            waiter.result(timeout=20)
