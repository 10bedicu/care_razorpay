"""POS races that only exist across connections and commits.

TestCase runs a test in one connection inside one transaction, so it can show
neither a commit nor a lock another worker holds. Each race here holds the
first writer inside its own service transaction, checks from the main
connection that its work is not committed yet, and then sends the second.
"""

import itertools
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import timedelta
from decimal import Decimal
from functools import wraps
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from care_razorpay.locks import lock_row
from care_razorpay.models import RazorpayPOSPayment, RazorpayPOSTerminal
from care_razorpay.reconciliation import record_payment
from care_razorpay.utils import ezetap
from django.db import DatabaseError, close_old_connections, connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from model_bakery import baker

from care.emr.models.account import Account
from care.emr.models.invoice import Invoice
from care.emr.models.payment_reconciliation import PaymentReconciliation
from care.emr.resources.invoice.spec import InvoiceStatusOptions
from care.utils.lock import ObjectLocked
from care.utils.time_util import care_now
from care_razorpay import pos
from tests.pos_base import FAKE_TXN_ID, PosSettingsMixin, result

Status = RazorpayPOSPayment.Status

# long enough for a writer that fails fast, short enough to keep the suite quick
SECOND_WRITER_WAIT = 3
# how long a writer that is meant to block is watched before it is let go
BLOCKED_FOR = 1

_request_ids = itertools.count(1)


def accepted(*args, **kwargs):
    return result(
        ezetap.PENDING, ok=True, request_id=f"RACE-REQ-{next(_request_ids):06d}"
    )


class Gate:
    """Holds the first caller after its work is done, until released."""

    def __init__(self):
        self.reached = Event()
        self.release = Event()

    def hold_after(self, function):
        @wraps(function)
        def held(*args, **kwargs):
            value = function(*args, **kwargs)
            if not self.reached.is_set():
                self.reached.set()
                self.release.wait(timeout=20)
            return value

        return held


@skipUnlessDBFeature("has_select_for_update_nowait", "has_select_for_no_key_update")
class POSConcurrencyTests(PosSettingsMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.configure_pos()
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
        patcher = patch.object(pos, "rebalance_account_task")
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_invoice(self, number) -> Invoice:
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

    def make_terminal(self, serial) -> RazorpayPOSTerminal:
        return RazorpayPOSTerminal.objects.create(
            facility=self.facility,
            name=f"Counter {serial}",
            serial_number=serial,
            terminal_type=RazorpayPOSTerminal.Type.ANDROID,
        )

    def in_another_connection(self, operation):
        close_old_connections()
        try:
            return operation()
        finally:
            connections["default"].close()

    def waited(self, future, timeout=SECOND_WRITER_WAIT) -> bool:
        """Whether the second writer was still running after ``timeout`` seconds."""
        try:
            future.exception(timeout=timeout)
        except FutureTimeoutError:
            return True
        return False

    def credits(self, invoice):
        return list(
            PaymentReconciliation.objects.filter(target_invoice=invoice).values_list(
                "reference_number", flat=True
            )
        )

    def create(self, invoice, terminal):
        return pos.create(self.user, invoice, terminal)

    def test_the_row_is_committed_before_the_vendor_is_called(self):
        invoice = self.make_invoice("INV-SEEN")
        terminal = self.make_terminal("RACE0001")
        seen = {}

        def push(creds, **sent):
            # what another worker (a refresh, the poller) can see meanwhile
            with ThreadPoolExecutor(max_workers=1) as executor:
                seen["rows"] = executor.submit(
                    self.in_another_connection,
                    lambda: list(
                        RazorpayPOSPayment.objects.values_list("status", "external_id")
                    ),
                ).result(timeout=10)
            return accepted()

        with patch.object(ezetap, "push", side_effect=push):
            row = self.create(invoice, terminal)

        self.assertEqual(seen["rows"], [(Status.INITIATING, row.external_id)])

    def test_the_row_and_its_request_id_survive_a_failure_after_the_push(self):
        invoice = self.make_invoice("INV-KEEP")
        terminal = self.make_terminal("RACE0002")

        def request_that_crashes():
            pos.create(self.user, invoice, terminal)
            msg = "the view failed after the push"
            raise RuntimeError(msg)

        original = pos.locked_pos_payment
        attempts = []

        def flaky(pk):
            attempts.append(pk)
            if len(attempts) == 1:
                raise DatabaseError("connection lost")
            return original(pk)

        with (
            patch.object(ezetap, "push", return_value=accepted()) as push,
            patch.object(pos, "locked_pos_payment", side_effect=flaky),
            patch.object(pos.time, "sleep"),
            ThreadPoolExecutor(max_workers=1) as executor,
            self.assertRaises(RuntimeError),
        ):
            executor.submit(self.in_another_connection, request_that_crashes).result(
                timeout=20
            )

        push.assert_called_once()
        row = RazorpayPOSPayment.objects.get()
        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(row.p2p_request_id, push.return_value.request_id)
        self.assertEqual(len(attempts), 2)

    def test_a_refresh_and_the_poller_record_one_payment_once(self):
        invoice = self.make_invoice("INV-ONCE")
        terminal = self.make_terminal("RACE0003")
        row = RazorpayPOSPayment.objects.create(
            invoice=invoice,
            terminal=terminal,
            created_by=self.user,
            amount=Decimal(100),
            mode="ALL",
            status=Status.PUSHED,
            p2p_request_id="RACE-PAID",
            pushed_at=care_now(),
        )
        paid = result(
            ezetap.PAID,
            txn_id=FAKE_TXN_ID,
            amount=Decimal(100),
            message_code="P2P_DEVICE_TXN_DONE",
            request_id="RACE-PAID",
            currency="INR",
        )
        gate = Gate()

        with (
            patch.object(ezetap, "status", return_value=paid),
            patch.object(
                pos, "record_payment", side_effect=gate.hold_after(record_payment)
            ) as writer,
            # without the throttle, only the row lock keeps the second writer out
            patch.object(
                pos, "status_key", side_effect=lambda row: f"race:{uuid4().hex}"
            ),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            refresh = executor.submit(
                self.in_another_connection, lambda: pos.refresh(row.pk)
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assertEqual(
                    self.credits(invoice), [], "the first writer has committed"
                )
                poll = executor.submit(self.in_another_connection, pos.poll_payments)
                poll_waited = self.waited(poll)
            finally:
                gate.release.set()
            refreshed = refresh.result(timeout=20)
            poll.result(timeout=20)

        self.assertFalse(poll_waited, "the poller waited for the refresh to commit")
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(self.credits(invoice), [FAKE_TXN_ID])
        self.assertEqual(refreshed.status, Status.PAID)

    def test_two_creates_on_one_terminal_push_once(self):
        terminal = self.make_terminal("RACE0004")
        first_invoice = self.make_invoice("INV-T1")
        second_invoice = self.make_invoice("INV-T2")
        gate = Gate()

        with (
            patch.object(ezetap, "push", side_effect=accepted) as push,
            patch.object(pos, "_new_row", gate.hold_after(pos._new_row)),  # noqa: SLF001
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(
                self.in_another_connection,
                lambda: self.create(first_invoice, terminal),
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assertFalse(
                    RazorpayPOSPayment.objects.exists(), "the first row is committed"
                )
                second = executor.submit(
                    self.in_another_connection,
                    lambda: self.create(second_invoice, terminal),
                )
                # the second insert waits to learn whether the first one commits
                second_blocked = self.waited(second, timeout=BLOCKED_FOR)
            finally:
                gate.release.set()
            winner = first.result(timeout=20)
            with self.assertRaises(pos.POSError) as refused:
                second.result(timeout=20)

        self.assertTrue(second_blocked)
        self.assertEqual(refused.exception.code, pos.TERMINAL_BUSY)
        self.assertEqual(refused.exception.payment, winner)
        self.assertIn("INV-T1", str(refused.exception.detail))
        push.assert_called_once()
        self.assertEqual(RazorpayPOSPayment.objects.count(), 1)

    def test_two_creates_on_one_invoice_push_once(self):
        invoice = self.make_invoice("INV-I")
        first_terminal = self.make_terminal("RACE0005")
        second_terminal = self.make_terminal("RACE0006")
        gate = Gate()

        with (
            patch.object(ezetap, "push", side_effect=accepted) as push,
            patch.object(pos, "_new_row", gate.hold_after(pos._new_row)),  # noqa: SLF001
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            first = executor.submit(
                self.in_another_connection, lambda: self.create(invoice, first_terminal)
            )
            try:
                self.assertTrue(gate.reached.wait(timeout=10))
                self.assertFalse(RazorpayPOSPayment.objects.exists())
                second = executor.submit(
                    self.in_another_connection,
                    lambda: self.create(invoice, second_terminal),
                )
                with self.assertRaises(ObjectLocked):
                    # turned away at once, not made to wait for the first
                    second.result(timeout=SECOND_WRITER_WAIT)
            finally:
                gate.release.set()
            winner = first.result(timeout=20)

        self.assertEqual(winner.status, Status.PUSHED)
        push.assert_called_once()
        self.assertEqual(RazorpayPOSPayment.objects.count(), 1)

    def test_the_clock_skips_a_row_another_writer_holds(self):
        invoice = self.make_invoice("INV-CLOCK")
        terminal = self.make_terminal("RACE0007")
        row = RazorpayPOSPayment.objects.create(
            invoice=invoice,
            terminal=terminal,
            amount=Decimal(100),
            mode="ALL",
            status=Status.PUSHED,
            p2p_request_id="RACE-HELD",
            # past the hard cap: the clock would expire it
            pushed_at=care_now() - timedelta(seconds=601),
        )
        holding, release = Event(), Event()

        def hold():
            with transaction.atomic():
                lock_row(RazorpayPOSPayment.objects, row.pk)
                holding.set()
                release.wait(timeout=20)

        with ThreadPoolExecutor(max_workers=2) as executor:
            holder = executor.submit(self.in_another_connection, hold)
            try:
                self.assertTrue(holding.wait(timeout=10))
                clock = executor.submit(self.in_another_connection, pos.advance_clock)
                clock_waited = self.waited(clock)
                skipped = clock.result(timeout=20) if not clock_waited else None
            finally:
                release.set()
            holder.result(timeout=20)
            clock.result(timeout=20)

        self.assertFalse(clock_waited, "the clock waited for the locked row")
        self.assertEqual(skipped, 0)
        row.refresh_from_db()
        self.assertEqual(row.status, Status.PUSHED)
        self.assertEqual(pos.advance_clock(), 1)
        row.refresh_from_db()
        self.assertEqual(row.status, Status.EXPIRED)

    def test_the_service_refuses_to_run_inside_another_transaction(self):
        invoice = self.make_invoice("INV-NESTED")
        terminal = self.make_terminal("RACE0008")

        with (
            patch.object(ezetap, "push", side_effect=accepted) as push,
            transaction.atomic(),
            self.assertRaisesMessage(RuntimeError, "durable"),
        ):
            self.create(invoice, terminal)

        push.assert_not_called()
        self.assertFalse(RazorpayPOSPayment.objects.exists())
        row = RazorpayPOSPayment.objects.create(
            invoice=invoice,
            terminal=terminal,
            amount=Decimal(100),
            mode="ALL",
            status=Status.PUSHED,
            p2p_request_id="RACE-NESTED",
            pushed_at=care_now(),
        )
        with transaction.atomic(), self.assertRaisesMessage(RuntimeError, "durable"):
            pos.apply(row.pk, result(ezetap.PENDING))
