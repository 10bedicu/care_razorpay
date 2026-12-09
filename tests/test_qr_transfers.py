from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

import requests
from care_razorpay.models import RazorpayCapturedPayment, RazorpayQRCode
from care_razorpay.reconciliation import record_payment
from care_razorpay.settings import DEFAULTS
from care_razorpay.settings import plugin_settings as settings
from care_razorpay.webhooks import dispatch_qr_code_event
from razorpay.errors import BadRequestError, GatewayError, ServerError

from care.utils.lock import Lock, ObjectLocked
from care.utils.time_util import care_now
from care_razorpay import tasks, transfers
from tests.test_reconciliation import ReconciliationTestBase, _qr_event

TransferStatus = RazorpayCapturedPayment.TransferStatus

SPENT = "The sum of amount requested for transfer is greater than the captured amount"


def transfer(transfer_id, recipient="acc_test", status="processed"):
    return {"id": transfer_id, "recipient": recipient, "status": status}


class TransferTestBase(ReconciliationTestBase):
    def setUp(self):
        super().setUp()
        enabled = self.transfers_enabled(enabled=True)
        gateway = patch("care_razorpay.transfers.razorpay_client")
        enabled.start()
        self.addCleanup(enabled.stop)
        self.gateway = gateway.start()
        self.addCleanup(gateway.stop)
        self.gateway.payment.transfers.return_value = {"items": []}
        self.gateway.payment.transfer.return_value = {
            "items": [transfer("trf_new", status="created")]
        }

    def transfers_enabled(self, *, enabled):
        return patch.object(settings, "RAZORPAY_QR_TRANSFER_ENABLED", new=enabled)

    def capture(self, number, reference="pay_qr", amount=40, **fields):
        """A captured QR payment waiting for its transfer, and its QR code."""
        invoice = self.make_invoice(number)
        record = self.make_qr(f"qr_{reference}", invoice)
        recorded = record_payment(
            invoice,
            reference=reference,
            amount=Decimal(str(amount)),
            channel=RazorpayCapturedPayment.Channel.QR_CODE,
            note="Paid.",
            qr_code=record,
            transfer=True,
            **fields,
        )
        return recorded.captured, record

    def assert_no_gateway_calls(self):
        self.assertEqual(self.gateway.method_calls, [])


class TestTransferAfterSettlement(TransferTestBase):
    def test_transfer_is_made_once_the_settlement_has_committed(self):
        invoice = self.make_invoice("INV-TRF-COMMIT")
        self.make_qr("qr_trf", invoice)
        self.queue_transfer.side_effect = tasks.create_qr_transfer

        with self.captureOnCommitCallbacks(execute=True):
            response = dispatch_qr_code_event(
                _qr_event("qr_trf", "pay_trf", invoice, amount=4000)
            )
            captured = RazorpayCapturedPayment.objects.get(reference="pay_trf")
            self.assertEqual(captured.transfer_status, TransferStatus.PENDING)
            self.queue_transfer.assert_not_called()
            self.assert_no_gateway_calls()

        self.assertEqual(response.status_code, 200)
        self.queue_transfer.assert_called_once_with(captured.pk)
        self.gateway.payment.transfers.assert_called_once_with("pay_trf")
        self.gateway.payment.transfer.assert_called_once_with(
            "pay_trf",
            {
                "transfers": [
                    {
                        "account": "acc_test",
                        "amount": 4000,
                        "currency": "INR",
                        "notes": {
                            "invoice_id": str(invoice.external_id),
                            "account_id": str(self.account.external_id),
                            "patient_id": str(self.patient.external_id),
                            "facility_id": str(self.facility.external_id),
                        },
                        "linked_account_notes": ["invoice_id"],
                        "on_hold": False,
                    }
                ]
            },
        )
        captured.refresh_from_db()
        self.assertEqual(captured.transfer_status, TransferStatus.CREATED)
        self.assertEqual(captured.transfer_id, "trf_new")
        self.assertFalse(captured.needs_review)

    def test_payment_credited_before_is_not_transferred_again(self):
        invoice = self.make_invoice("INV-TRF-REPLAY")
        self.make_qr("qr_trf_replay", invoice)
        event = _qr_event("qr_trf_replay", "pay_trf_replay", invoice, amount=4000)

        with self.captureOnCommitCallbacks(execute=True):
            dispatch_qr_code_event(event)
        with self.captureOnCommitCallbacks(execute=True):
            dispatch_qr_code_event(event)

        self.queue_transfer.assert_called_once()

    def test_nothing_is_transferred_while_the_setting_is_off(self):
        invoice = self.make_invoice("INV-TRF-OFF")
        self.make_qr("qr_trf_off", invoice)
        self.queue_transfer.side_effect = tasks.create_qr_transfer

        with (
            self.transfers_enabled(enabled=False),
            self.captureOnCommitCallbacks(execute=True),
        ):
            dispatch_qr_code_event(
                _qr_event("qr_trf_off", "pay_trf_off", invoice, amount=4000)
            )

        captured = RazorpayCapturedPayment.objects.get(reference="pay_trf_off")
        self.assertEqual(captured.transfer_status, TransferStatus.NOT_REQUIRED)
        self.queue_transfer.assert_not_called()
        self.assert_no_gateway_calls()

    def test_setting_turned_off_stops_transfers_already_waiting(self):
        captured, _record = self.capture("INV-TRF-TURNED-OFF")

        with self.transfers_enabled(enabled=False):
            self.assertIsNone(transfers.ensure_transfer(captured.pk))
            tasks.create_qr_transfer(captured.pk)
            tasks.retry_qr_transfers()

        captured.refresh_from_db()
        self.assertEqual(captured.transfer_status, TransferStatus.PENDING)
        self.assert_no_gateway_calls()

    def test_payment_links_are_never_transferred_from_here(self):
        # their transfer is part of the order Razorpay creates for the link
        invoice = self.make_invoice("INV-TRF-LINK")
        recorded = record_payment(
            invoice,
            reference="pay_link",
            amount=Decimal(40),
            channel=RazorpayCapturedPayment.Channel.PAYMENT_LINK,
            note="Paid.",
        )

        self.assertIsNone(transfers.ensure_transfer(recorded.captured.pk))

        self.assertEqual(recorded.captured.transfer_status, TransferStatus.NOT_REQUIRED)
        self.assert_no_gateway_calls()


class TestEnsureTransfer(TransferTestBase):
    def test_existing_transfer_to_the_account_is_adopted(self):
        captured, _record = self.capture("INV-TRF-ADOPT")
        self.gateway.payment.transfers.return_value = {
            "items": [
                transfer("trf_failed", status="failed"),
                transfer("trf_reversed", status="reversed"),
                transfer("trf_elsewhere", recipient="acc_other"),
                transfer("trf_earlier"),
            ]
        }

        status = transfers.ensure_transfer(captured.pk)

        self.assertEqual(status, TransferStatus.CREATED)
        self.gateway.payment.transfer.assert_not_called()
        captured.refresh_from_db()
        self.assertEqual(captured.transfer_id, "trf_earlier")
        self.assertEqual(captured.transfer_status, TransferStatus.CREATED)

    def test_refusal_for_a_spent_payment_adopts_the_transfer_that_spent_it(self):
        captured, _record = self.capture("INV-TRF-SPENT")
        self.gateway.payment.transfers.side_effect = [
            {"items": []},
            {"items": [transfer("trf_lost", status="pending")]},
        ]
        self.gateway.payment.transfer.side_effect = BadRequestError(SPENT)

        transfers.ensure_transfer(captured.pk)

        captured.refresh_from_db()
        self.assertEqual(captured.transfer_status, TransferStatus.CREATED)
        self.assertEqual(captured.transfer_id, "trf_lost")
        self.assertEqual(captured.transfer_attempts, 0)

    def test_refusal_with_no_transfer_to_adopt_is_a_failure(self):
        captured, _record = self.capture("INV-TRF-SPENT-ELSEWHERE")
        self.gateway.payment.transfer.side_effect = BadRequestError(SPENT)

        with self.assertLogs(transfers.logger, level="WARNING"):
            status = transfers.ensure_transfer(captured.pk)

        self.assertEqual(status, TransferStatus.FAILED)
        captured.refresh_from_db()
        self.assertEqual(captured.transfer_id, "")
        self.assertEqual(captured.transfer_error, f"BadRequestError: {SPENT}")

    def test_transfer_that_is_created_dead_is_a_failure(self):
        captured, _record = self.capture("INV-TRF-DEAD")
        self.gateway.payment.transfer.return_value = {
            "items": [transfer("trf_dead", status="failed")]
        }

        with self.assertLogs(transfers.logger, level="WARNING"):
            transfers.ensure_transfer(captured.pk)

        captured.refresh_from_db()
        self.assertEqual(captured.transfer_status, TransferStatus.FAILED)
        self.assertEqual(captured.transfer_id, "")
        self.assertIn("trf_dead is failed", captured.transfer_error)

    def test_transfer_already_made_is_left_alone(self):
        captured, _record = self.capture("INV-TRF-DONE")
        transfers.ensure_transfer(captured.pk)
        self.gateway.reset_mock()

        self.assertIsNone(transfers.ensure_transfer(captured.pk))

        self.assert_no_gateway_calls()

    def test_failures_are_counted_and_flagged_after_the_last_attempt(self):
        captured, record = self.capture("INV-TRF-FAIL")
        self.gateway.payment.transfer.side_effect = RuntimeError("gateway down")

        with (
            patch.object(settings, "RAZORPAY_QR_TRANSFER_MAX_ATTEMPTS", new=2),
            self.assertLogs(transfers.logger, level="WARNING") as logs,
        ):
            transfers.ensure_transfer(captured.pk)
            captured.refresh_from_db()
            record.refresh_from_db()
            self.assertEqual(captured.transfer_status, TransferStatus.FAILED)
            self.assertEqual(captured.transfer_attempts, 1)
            self.assertEqual(captured.transfer_error, "RuntimeError: gateway down")
            self.assertFalse(captured.needs_review)
            self.assertFalse(record.needs_review)

            transfers.ensure_transfer(captured.pk)
            captured.refresh_from_db()
            record.refresh_from_db()
            self.assertEqual(captured.transfer_attempts, 2)
            self.assertTrue(captured.needs_review)
            self.assertEqual(captured.review_reason, transfers.GAVE_UP)
            self.assertTrue(record.needs_review)
            self.assertEqual(record.review_reason, transfers.GAVE_UP)

            # given up: the sweep does not come back to it
            self.gateway.reset_mock()
            transfers.retry_transfers()
            self.assert_no_gateway_calls()

        self.assertEqual(
            [line.split(":")[0] for line in logs.output], ["WARNING", "ERROR"]
        )
        # the money was received all the same
        self.assertEqual(captured.reconciliation.amount, Decimal(40))

    def test_later_success_clears_the_error(self):
        captured, _record = self.capture("INV-TRF-RECOVER")
        self.gateway.payment.transfers.side_effect = [
            RuntimeError("gateway down"),
            {"items": []},
        ]

        with self.assertLogs(transfers.logger, level="WARNING"):
            transfers.ensure_transfer(captured.pk)
        transfers.retry_transfers()

        captured.refresh_from_db()
        self.assertEqual(captured.transfer_status, TransferStatus.CREATED)
        self.assertEqual(captured.transfer_id, "trf_new")
        self.assertEqual(captured.transfer_error, "")
        self.assertEqual(captured.transfer_attempts, 1)

    def assert_skipped(self, captured, record, reason):
        with self.assertLogs(transfers.logger, level="ERROR"):
            status = transfers.ensure_transfer(captured.pk)

        self.assertEqual(status, TransferStatus.SKIPPED)
        self.gateway.payment.transfer.assert_not_called()
        captured.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual(captured.transfer_status, TransferStatus.SKIPPED)
        self.assertEqual(captured.review_reason, reason)
        self.assertTrue(record.needs_review)
        self.assertEqual(record.review_reason, reason)
        # skipped is final
        self.assertIsNone(transfers.ensure_transfer(captured.pk))

    def test_skipped_without_an_enabled_account(self):
        captured, record = self.capture("INV-TRF-NO-ACCOUNT")
        self.razorpay_account.is_enabled = False
        self.razorpay_account.save(update_fields=["is_enabled"])

        self.assert_skipped(captured, record, transfers.NO_ACCOUNT)
        self.assert_no_gateway_calls()

    def test_skipped_under_one_rupee(self):
        captured, record = self.capture("INV-TRF-SMALL", amount="0.99")

        self.assert_skipped(captured, record, transfers.TOO_SMALL)
        self.assert_no_gateway_calls()

    def test_skipped_when_the_payment_is_too_old(self):
        captured, record = self.capture(
            "INV-TRF-OLD", paid_at=care_now() - timedelta(days=1, minutes=1)
        )

        self.assert_skipped(captured, record, transfers.TOO_OLD)
        # looked for a transfer made earlier, and made none
        self.gateway.payment.transfers.assert_called_once_with("pay_qr")

    def test_old_payment_whose_transfer_was_already_made_adopts_it(self):
        captured, record = self.capture(
            "INV-TRF-OLD-DONE", paid_at=care_now() - timedelta(days=3)
        )
        self.gateway.payment.transfers.return_value = {
            "items": [transfer("trf_long_ago")]
        }

        status = transfers.ensure_transfer(captured.pk)

        self.assertEqual(status, TransferStatus.CREATED)
        self.gateway.payment.transfer.assert_not_called()
        captured.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual(captured.transfer_id, "trf_long_ago")
        self.assertFalse(captured.needs_review)
        self.assertFalse(record.needs_review)

    def test_one_rupee_paid_within_the_window_is_transferred(self):
        captured, _record = self.capture(
            "INV-TRF-EDGE", amount=1, paid_at=care_now() - timedelta(hours=23)
        )

        self.assertEqual(transfers.ensure_transfer(captured.pk), TransferStatus.CREATED)
        self.assertEqual(
            self.gateway.payment.transfer.call_args.args[1]["transfers"][0]["amount"],
            100,
        )

    def test_payment_for_a_qr_care_has_no_row_for_is_transferred(self):
        invoice = self.make_invoice("INV-TRF-ORPHAN")
        self.queue_transfer.side_effect = tasks.create_qr_transfer

        with self.captureOnCommitCallbacks(execute=True):
            dispatch_qr_code_event(
                _qr_event("qr_trf_orphan", "pay_trf_orphan", invoice, amount=4000)
            )

        captured = RazorpayCapturedPayment.objects.get(reference="pay_trf_orphan")
        self.assertIsNone(captured.qr_code)
        self.assertEqual(captured.transfer_status, TransferStatus.CREATED)

    def test_transfer_in_progress_elsewhere_is_left_to_it(self):
        captured, _record = self.capture("INV-TRF-BUSY")

        with Lock(f"razorpay:qr_transfer:{captured.pk}", 120):
            with self.assertRaises(ObjectLocked):
                transfers.ensure_transfer(captured.pk)
            tasks.create_qr_transfer(captured.pk)

        self.assert_no_gateway_calls()

    def test_review_flag_waits_while_the_qr_code_is_being_settled(self):
        captured, record = self.capture("INV-TRF-QR-BUSY", amount="0.50")

        with (
            patch("care_razorpay.transfers.lock_row", side_effect=ObjectLocked),
            self.assertRaises(ObjectLocked),
        ):
            transfers.ensure_transfer(captured.pk)

        # nothing half-written: the sweep takes it up again
        captured.refresh_from_db()
        record.refresh_from_db()
        self.assertEqual(captured.transfer_status, TransferStatus.PENDING)
        self.assertFalse(captured.needs_review)
        self.assertFalse(record.needs_review)
        self.assert_skipped(captured, record, transfers.TOO_SMALL)


class TestRetrySweep(TransferTestBase):
    def with_status(self, captured, status, attempts=0):
        RazorpayCapturedPayment.objects.filter(pk=captured.pk).update(
            transfer_status=status, transfer_attempts=attempts
        )

    def test_takes_pending_and_failed_transfers_only(self):
        rows = {}
        for name, status, attempts in (
            ("waiting", TransferStatus.PENDING, 0),
            ("failed", TransferStatus.FAILED, 4),
            ("given_up", TransferStatus.FAILED, 5),
            ("created", TransferStatus.CREATED, 0),
            ("skipped", TransferStatus.SKIPPED, 0),
            ("unasked", TransferStatus.NOT_REQUIRED, 0),
        ):
            rows[name], _record = self.capture(f"INV-SWEEP-{name}", f"pay_{name}")
            self.with_status(rows[name], status, attempts)

        tasks.retry_qr_transfers()

        self.assertEqual(
            [call.args[0] for call in self.gateway.payment.transfer.call_args_list],
            ["pay_waiting", "pay_failed"],
        )
        for name in ("waiting", "failed"):
            rows[name].refresh_from_db()
            self.assertEqual(rows[name].transfer_status, TransferStatus.CREATED)

    def captures(self, name, count):
        return [
            self.capture(f"INV-SWEEP-{name}-{number}", f"pay_{name}_{number}")[0]
            for number in range(count)
        ]

    def attempts(self, rows):
        for row in rows:
            row.refresh_from_db()
        return [row.transfer_attempts for row in rows]

    def test_stops_while_razorpay_is_not_answering(self):
        outages = (
            (requests.exceptions.ReadTimeout("read timed out"), "timeout"),
            (requests.exceptions.ConnectionError("connection reset"), "reset"),
            (ServerError("The server encountered an error"), "server"),
            (GatewayError("The gateway request timed out"), "gateway"),
        )
        for outage, name in outages:
            with self.subTest(outage=type(outage).__name__):
                rows = self.captures(name, 3)
                self.gateway.payment.transfers.reset_mock()
                self.gateway.payment.transfers.side_effect = outage

                with self.assertLogs(transfers.logger, level="WARNING") as logs:
                    transfers.retry_transfers()

                self.assertEqual(self.gateway.payment.transfers.call_count, 2)
                self.assertEqual(self.attempts(rows), [1, 1, 0])
                self.assertIn("not answering", logs.output[-1])
                # out of the way of the next outage
                RazorpayCapturedPayment.objects.filter(
                    pk__in=[row.pk for row in rows]
                ).update(transfer_status=TransferStatus.SKIPPED)

    def test_transfers_razorpay_refuses_do_not_hold_up_the_rest(self):
        # as for a facility whose account id is wrong; its payments are the oldest
        refused = self.captures("refused", 3)
        behind, _record = self.capture("INV-SWEEP-BEHIND", "pay_behind")

        def refuse_or_transfer(payment_id, payload):
            if payment_id.startswith("pay_refused"):
                raise BadRequestError("The account id provided is invalid")
            return {"items": [transfer("trf_behind", status="created")]}

        self.gateway.payment.transfer.side_effect = refuse_or_transfer

        with self.assertLogs(transfers.logger, level="WARNING") as logs:
            transfers.retry_transfers()

        self.assertEqual(self.attempts(refused), [1, 1, 1])
        behind.refresh_from_db()
        self.assertEqual(behind.transfer_status, TransferStatus.CREATED)
        self.assertEqual(behind.transfer_id, "trf_behind")
        self.assertFalse(any("not answering" in line for line in logs.output))

    def test_outages_that_are_not_in_a_row_do_not_stop_the_sweep(self):
        rows = self.captures("flaky", 4)
        self.gateway.payment.transfers.side_effect = [
            requests.exceptions.ReadTimeout("read timed out"),
            {"items": []},
            requests.exceptions.ReadTimeout("read timed out"),
            {"items": []},
        ]

        with self.assertLogs(transfers.logger, level="WARNING"):
            transfers.retry_transfers()

        self.assertEqual(self.attempts(rows), [1, 0, 1, 0])
        self.assertEqual(
            [row.transfer_status for row in rows],
            [
                TransferStatus.FAILED,
                TransferStatus.CREATED,
                TransferStatus.FAILED,
                TransferStatus.CREATED,
            ],
        )

    def test_transfer_whose_failure_cannot_be_saved_does_not_stop_the_sweep(self):
        # it gains no attempt, so it stays the oldest row of every sweep
        stuck = self.captures("stuck", 2)
        behind, _record = self.capture("INV-SWEEP-UNSTUCK", "pay_unstuck")
        attempt = transfers._transfer  # noqa: SLF001

        def break_or_attempt(captured):
            if captured.pk in {row.pk for row in stuck}:
                raise RuntimeError("could not save")
            return attempt(captured)

        with (
            patch.object(transfers, "_transfer", break_or_attempt),
            self.assertLogs(transfers.logger, level="ERROR") as logs,
        ):
            transfers.retry_transfers()

        self.assertEqual(len(logs.output), 2)
        self.assertEqual(self.attempts(stuck), [0, 0])
        behind.refresh_from_db()
        self.assertEqual(behind.transfer_status, TransferStatus.CREATED)

    def test_transfer_handled_elsewhere_does_not_stop_the_rest(self):
        busy, _record = self.capture("INV-SWEEP-BUSY", "pay_busy")
        self.capture("INV-SWEEP-FREE", "pay_free")

        with Lock(f"razorpay:qr_transfer:{busy.pk}", 120):
            transfers.retry_transfers()

        self.gateway.payment.transfer.assert_called_once()
        self.assertEqual(self.gateway.payment.transfer.call_args.args[0], "pay_free")

    def test_sweep_is_scheduled_only_when_transfers_are_enabled(self):
        def scheduled():
            sender = Mock()
            tasks.setup_periodic_tasks(sender)
            return {
                call.kwargs["name"]: call.args[0]
                for call in sender.add_periodic_task.call_args_list
            }

        self.assertEqual(scheduled()["razorpay_retry_qr_transfers"], 300)
        with self.transfers_enabled(enabled=False):
            self.assertNotIn("razorpay_retry_qr_transfers", scheduled())
            self.assertIn("razorpay_replay_failed_webhook_events", scheduled())


class TestTransferSettings(TransferTestBase):
    def test_defaults(self):
        self.assertEqual(DEFAULTS["RAZORPAY_QR_TRANSFER_MAX_ATTEMPTS"], 5)
        self.assertEqual(DEFAULTS["RAZORPAY_QR_TRANSFER_RETRY_INTERVAL"], 300)
        self.assertEqual(DEFAULTS["RAZORPAY_QR_TRANSFER_MAX_AGE"], 86400)

    def test_qr_record_is_flagged_once_for_the_same_reason(self):
        captured, record = self.capture("INV-TRF-FLAG-ONCE")
        self.gateway.payment.transfer.side_effect = RuntimeError("gateway down")

        with (
            patch.object(settings, "RAZORPAY_QR_TRANSFER_MAX_ATTEMPTS", new=1),
            self.assertLogs(transfers.logger, level="ERROR"),
        ):
            transfers.ensure_transfer(captured.pk)
            # a retry made by hand after the sweep gave up
            transfers.ensure_transfer(captured.pk)

        record = RazorpayQRCode.objects.get(pk=record.pk)
        self.assertEqual(record.review_reason, transfers.GAVE_UP)
        captured.refresh_from_db()
        self.assertEqual(captured.review_reason, transfers.GAVE_UP)
        self.assertEqual(captured.transfer_attempts, 2)
