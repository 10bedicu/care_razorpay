from contextlib import contextmanager

from care_razorpay.models import (
    RazorpayPOSConfig,
    RazorpayPOSPayment,
    RazorpayPOSTerminal,
)
from care_razorpay.pos_credentials import (
    SOURCE_DEPLOYMENT,
    SOURCE_FACILITY,
    pos_credentials,
)
from django.db import IntegrityError, transaction
from django.db.models.signals import post_delete, pre_delete

from tests.pos_base import (
    FAKE_API_KEY,
    FAKE_ORG_CODE,
    FAKE_REQUEST_ID,
    FAKE_TXN_ID,
    FAKE_USERNAME,
    PosTestBase,
)

Status = RazorpayPOSPayment.Status
FACILITY_KEY = "fake-facility-app-key"


class ConstraintTestBase(PosTestBase):
    @contextmanager
    def violates(self, constraint: str):
        with self.assertRaisesMessage(IntegrityError, constraint), transaction.atomic():
            yield


class TestTerminal(ConstraintTestBase):
    def test_serial_is_unique_per_type_ignoring_case(self):
        self.make_terminal("AbC123")

        with self.violates("razorpay_pos_terminal_unique_serial"):
            self.make_terminal("abc123")

    def test_serial_is_unique_across_facilities(self):
        self.make_terminal("AbC123")
        other = self.create_facility(self.user)

        with self.violates("razorpay_pos_terminal_unique_serial"):
            self.make_terminal("ABC123", facility=other)

    def test_same_serial_on_another_type_is_another_device(self):
        self.make_terminal("AbC123")

        soundbox = self.make_terminal(
            "AbC123", terminal_type=RazorpayPOSTerminal.Type.SOUNDBOX
        )

        self.assertEqual(soundbox.device_id, "AbC123|razorpay_pos_soundbox")

    def test_a_removed_terminal_frees_its_serial(self):
        self.make_terminal("AbC123").delete()

        self.make_terminal("abc123")

        self.assertEqual(
            RazorpayPOSTerminal._base_manager.filter(  # noqa: SLF001
                serial_number__iexact="abc123"
            ).count(),
            2,
        )


class TestPaymentConstraints(ConstraintTestBase):
    def setUp(self):
        super().setUp()
        self.terminal = self.make_terminal()
        self.invoice = self.make_invoice()

    def test_one_active_payment_per_terminal(self):
        for status in RazorpayPOSPayment.ACTIVE:
            with self.subTest(status=status):
                blocker = self.make_pos_payment(terminal=self.terminal, status=status)
                with self.violates("razorpay_pos_one_active_per_terminal"):
                    self.make_pos_payment(terminal=self.terminal)
                blocker.delete()

    def test_one_active_payment_per_invoice(self):
        for status in RazorpayPOSPayment.ACTIVE:
            with self.subTest(status=status):
                blocker = self.make_pos_payment(invoice=self.invoice, status=status)
                with self.violates("razorpay_pos_one_active_per_invoice"):
                    self.make_pos_payment(invoice=self.invoice)
                blocker.delete()

    def test_closed_payments_hold_nothing(self):
        for status in RazorpayPOSPayment.CLOSED:
            self.make_pos_payment(
                invoice=self.invoice, terminal=self.terminal, status=status
            )

        active = self.make_pos_payment(invoice=self.invoice, terminal=self.terminal)

        self.assertTrue(active.is_active)

    def test_request_id_is_unique_when_set(self):
        self.make_pos_payment(p2p_request_id=FAKE_REQUEST_ID, status=Status.FAILED)

        with self.violates("razorpay_pos_unique_request"):
            self.make_pos_payment(p2p_request_id=FAKE_REQUEST_ID, status=Status.FAILED)

        self.make_pos_payment(status=Status.FAILED)
        self.make_pos_payment(status=Status.FAILED)

    def test_a_vendor_transaction_is_paid_once(self):
        first = self.make_invoice("INV-POS-1")
        second = self.make_invoice("INV-POS-2")
        self.make_pos_payment(
            invoice=first,
            status=Status.PAID,
            txn_id=FAKE_TXN_ID,
            reconciliation=self.make_reconciliation(first, reference="r1"),
        )

        with self.violates("razorpay_pos_unique_paid_txn"):
            self.make_pos_payment(
                invoice=second,
                status=Status.PAID,
                txn_id=FAKE_TXN_ID,
                reconciliation=self.make_reconciliation(second, reference="r2"),
            )

        # the same transaction seen on rows that did not settle is not a conflict
        self.make_pos_payment(invoice=second, status=Status.FAILED, txn_id=FAKE_TXN_ID)

    def test_amount_must_be_positive(self):
        for amount in ("0", "-1.00"):
            with (
                self.subTest(amount=amount),
                self.violates("razorpay_pos_amount_positive"),
            ):
                self.make_pos_payment(amount=amount)

    def test_paid_needs_a_reconciliation(self):
        with self.violates("razorpay_pos_paid_has_reconciliation"):
            self.make_pos_payment(status=Status.PAID, txn_id=FAKE_TXN_ID)

    def test_a_reconciliation_belongs_to_one_payment(self):
        reconciliation = self.make_reconciliation(self.invoice)
        self.make_pos_payment(status=Status.FAILED, reconciliation=reconciliation)

        with self.violates("razorpaypospayment_reconciliation_id_key"):
            self.make_pos_payment(status=Status.FAILED, reconciliation=reconciliation)


class TestPaymentHelpers(PosTestBase):
    def test_reference_is_the_external_id(self):
        payment = self.make_pos_payment()

        self.assertEqual(payment.reference, payment.external_id.hex)
        self.assertEqual(len(payment.reference), 32)

    def test_active_and_closed_statuses(self):
        self.assertEqual(
            set(RazorpayPOSPayment.ACTIVE) | set(RazorpayPOSPayment.CLOSED),
            set(Status.values) - {Status.PAID},
        )
        self.assertFalse(
            set(RazorpayPOSPayment.ACTIVE) & set(RazorpayPOSPayment.CLOSED)
        )

    def test_flag_for_review_adds_each_reason_once(self):
        payment = self.make_pos_payment()

        self.assertTrue(payment.flag_for_review("push_unconfirmed"))
        self.assertFalse(payment.flag_for_review("push_unconfirmed"))
        self.assertTrue(payment.flag_for_review("vendor_amount_missing"))

        self.assertTrue(payment.needs_review)
        self.assertEqual(
            payment.review_reason, "push_unconfirmed\nvendor_amount_missing"
        )


class TestConfig(PosTestBase):
    def make_config(self, facility=None, **fields):
        fields.setdefault("username", "facility-user")
        fields.setdefault("api_key", FACILITY_KEY)
        return RazorpayPOSConfig.objects.create(
            facility=facility or self.facility, **fields
        )

    def capture_deleted_keys(self):
        seen = []

        def receiver(sender, instance, **kwargs):
            seen.append(instance.__dict__.get("api_key"))

        for signal in (pre_delete, post_delete):
            signal.connect(receiver, sender=RazorpayPOSConfig, weak=False)
            self.addCleanup(signal.disconnect, receiver, sender=RazorpayPOSConfig)
        return seen

    def test_delete_removes_the_row_with_the_key_blanked_first(self):
        config = self.make_config()
        seen = self.capture_deleted_keys()

        config.delete()

        self.assertEqual(seen, ["", ""])
        self.assertFalse(
            RazorpayPOSConfig._base_manager.filter(pk=config.pk).exists()  # noqa: SLF001
        )

    def test_remove_for_facility_also_removes_soft_deleted_rows(self):
        config = self.make_config()
        RazorpayPOSConfig.objects.filter(pk=config.pk).update(deleted=True)
        seen = self.capture_deleted_keys()

        removed = RazorpayPOSConfig.remove_for_facility(self.facility.pk)

        self.assertEqual(removed, 1)
        self.assertEqual(seen, ["", ""])
        self.make_config()


class TestCredentials(PosTestBase):
    def test_not_configured_without_a_host(self):
        self.pos_settings(
            RAZORPAY_POS_USERNAME=FAKE_USERNAME, RAZORPAY_POS_APP_KEY=FAKE_API_KEY
        )
        RazorpayPOSConfig.objects.create(
            facility=self.facility, username="facility-user", api_key=FACILITY_KEY
        )

        self.assertIsNone(pos_credentials(self.facility))

    def test_not_configured_by_default(self):
        self.assertIsNone(pos_credentials(self.facility))

    def test_deployment_credentials(self):
        self.configure_pos(
            RAZORPAY_POS_USERNAME=f" {FAKE_USERNAME} ",
            RAZORPAY_POS_ORG_CODE=FAKE_ORG_CODE,
        )

        creds = pos_credentials(self.facility)

        self.assertEqual(creds.source, SOURCE_DEPLOYMENT)
        self.assertEqual(creds.username, FAKE_USERNAME)
        self.assertEqual(creds.api_key, FAKE_API_KEY)
        self.assertEqual(creds.org_code, FAKE_ORG_CODE)
        self.assertNotIn(FAKE_API_KEY, repr(creds))

    def test_deployment_needs_username_and_key(self):
        for missing in ("RAZORPAY_POS_USERNAME", "RAZORPAY_POS_APP_KEY"):
            with self.subTest(missing=missing):
                self.configure_pos(**{missing: ""})
                self.assertIsNone(pos_credentials(self.facility))

    def test_facility_override_wins(self):
        self.configure_pos()
        RazorpayPOSConfig.objects.create(
            facility=self.facility,
            username="facility-user",
            api_key=FACILITY_KEY,
            org_code="FACILITY_ORG",
        )

        creds = pos_credentials(self.facility.pk)

        self.assertEqual(creds.source, SOURCE_FACILITY)
        self.assertEqual(
            (creds.username, creds.api_key, creds.org_code),
            ("facility-user", FACILITY_KEY, "FACILITY_ORG"),
        )
        self.assertNotIn(FACILITY_KEY, repr(creds))

    def test_facility_override_works_without_deployment_credentials(self):
        self.pos_settings(RAZORPAY_POS_BASE_URL="https://pos-vendor.invalid")
        RazorpayPOSConfig.objects.create(
            facility=self.facility, username="facility-user", api_key=FACILITY_KEY
        )

        self.assertEqual(pos_credentials(self.facility).source, SOURCE_FACILITY)

    def test_incomplete_override_never_falls_back_to_the_deployment(self):
        self.configure_pos()
        RazorpayPOSConfig.objects.create(
            facility=self.facility, username="facility-user", api_key=""
        )

        self.assertIsNone(pos_credentials(self.facility))

    def test_other_facilities_keep_the_deployment_credentials(self):
        self.configure_pos()
        RazorpayPOSConfig.objects.create(
            facility=self.facility, username="facility-user", api_key=FACILITY_KEY
        )
        other = self.create_facility(self.user)

        self.assertEqual(pos_credentials(other).source, SOURCE_DEPLOYMENT)

    def test_soft_deleted_override_is_ignored_and_can_be_replaced(self):
        self.configure_pos()
        config = RazorpayPOSConfig.objects.create(
            facility=self.facility, username="facility-user", api_key=FACILITY_KEY
        )
        RazorpayPOSConfig.objects.filter(pk=config.pk).update(deleted=True)

        self.assertEqual(pos_credentials(self.facility).source, SOURCE_DEPLOYMENT)

        RazorpayPOSConfig.remove_for_facility(self.facility.pk)
        RazorpayPOSConfig.objects.create(
            facility=self.facility, username="replacement", api_key=FACILITY_KEY
        )
        self.assertEqual(pos_credentials(self.facility).username, "replacement")
