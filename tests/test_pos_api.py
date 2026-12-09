"""The POS HTTP API: who may do what, the error envelope, the shapes, the app key.

The vendor is mocked at the HTTP layer with the bodies the sandbox sent; any
call a test did not plan for fails it (PosSettingsMixin).
"""

import itertools
import logging
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import requests
from care_razorpay.models import (
    RazorpayPOSConfig,
    RazorpayPOSPayment,
    RazorpayPOSTerminal,
)
from care_razorpay.settings import REQUIRED_SETTINGS
from django.test import override_settings
from django.urls import resolve
from django.utils.dateparse import parse_datetime
from model_bakery import baker

from care.emr.locks.billing import InvoiceLock
from care.emr.models.invoice import Invoice
from care.emr.models.location import FacilityLocation
from care.emr.models.payment_reconciliation import PaymentReconciliation
from care.emr.resources.invoice.spec import InvoiceStatusOptions
from care.emr.resources.payment_reconciliation.spec import (
    PaymentReconciliationStatusOptions,
)
from care.security.permissions.facility import FacilityPermissions
from care.security.permissions.payment_reconciliation import (
    PaymentReconciliationPermissions,
)
from care.utils.lock import ObjectLocked
from care.utils.time_util import care_now
from care_razorpay import pos
from tests.pos_base import (
    FAKE_API_KEY,
    FAKE_SERIAL,
    FAKE_TXN_ID,
    FAKE_USERNAME,
    LIVE_CANCEL_ACCEPTED,
    LIVE_PAY_ACCEPTED,
    LIVE_PAY_DEVICE_BUSY,
    LIVE_STATUS_WAITING,
    POS_SETTINGS,
    SENSITIVE_VALUES,
    PosTestBase,
    doc_authorized_body,
)

Status = RazorpayPOSPayment.Status

CONFIG_URL = "/api/care_razorpay/pos_config/{}/"
TERMINAL_URL = "/api/care_razorpay/pos_terminal/"
PAYMENT_URL = "/api/care_razorpay/pos_payment/"

# a facility's own key, distinct from the deployment's FAKE_API_KEY
FAKE_OVERRIDE_KEY = "fake-facility-override-key-0001"
FAKE_OTHER_OVERRIDE_KEY = "fake-facility-override-key-0002"

READ = PaymentReconciliationPermissions.can_read_payment_reconciliation.name
WRITE = PaymentReconciliationPermissions.can_write_payment_reconciliation.name
UPDATE_FACILITY = FacilityPermissions.can_update_facility.name

# outsider: no role; reader: READ; writer: WRITE; admin: may update the
# facility (manages terminals); superuser
ACTORS = ("outsider", "reader", "writer", "admin", "superuser")
CREATED = 201

CONFIG_KEYS = {
    "facility",
    "configured",
    "credential_source",
    "deployment_configured",
    "active_terminal_count",
    "payment_timeout_seconds",
    "permissions",
    "override",
}
TERMINAL_KEYS = {
    "id",
    "name",
    "terminal_type",
    "serial_last4",
    "location",
    "is_active",
    "busy",
    "modes",
    "serial_number",
    "account_label",
}
MANAGER_ONLY_TERMINAL_KEYS = {"serial_number", "account_label"}
RECORD_KEYS = {
    "id",
    "invoice_id",
    "invoice_number",
    "terminal",
    "amount",
    "mode",
    "status",
    "vendor_stage",
    "error_code",
    "error_message",
    "paid_amount",
    "method",
    "reconciliation_id",
    "txn",
    "needs_review",
    "review_reason",
    "cancel_source",
    "can_cancel",
    "vendor_reachable",
    "created_by",
    "created_date",
    "pushed_at",
    "timeout_at",
    "server_time",
}
TXN_KEYS = {
    "txn_id",
    "rrn",
    "auth_code",
    "payment_mode",
    "card_brand",
    "card_type",
    "card_last4",
    "tid",
    "mid",
    "paid_at",
}
LIST_KEYS = {"count", "results", "outstanding", "active_payment_id", "blocked_code"}

_ids = itertools.count(1)


def new_request_id() -> str:
    return f"261208000000000E4{next(_ids):08d}"


def new_serial() -> str:
    return f"API{next(_ids):07d}"


def ago(seconds: float):
    return care_now() - timedelta(seconds=seconds)


class PosApiTestBase(PosTestBase):
    def setUp(self):
        super().setUp()
        self.configure_pos()
        self.rebalance = self.start(patch.object(pos, "rebalance_account_task"))
        organization = self.create_facility_organization(self.facility)
        self.outsider = self.create_user()
        self.reader = self.user_with(organization, [READ])
        self.writer = self.user_with(organization, [WRITE])
        # may change the facility, so manages its terminals; collects nothing
        self.admin = self.user_with(
            self.facility.default_internal_organization, [UPDATE_FACILITY]
        )
        self.superuser = self.user
        self.invoice = self.make_invoice("INV-API", Decimal(100))
        self.terminal = self.make_terminal()
        self.as_user(self.superuser)

    def start(self, patcher):
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def user_with(self, organization, permissions):
        user = self.create_user()
        role = self.create_role_with_permissions(permissions)
        self.attach_role_facility_organization_user(organization, user, role)
        return user

    def as_user(self, user):
        self.client.force_authenticate(user=user)

    def other_facility(self):
        return self.create_facility(self.create_super_user())

    def accept_push(self) -> str:
        request_id = new_request_id()
        self.vendor_answers({**LIVE_PAY_ACCEPTED, "p2pRequestId": request_id})
        return request_id

    def pushed(self, invoice=None, terminal=None, **fields) -> RazorpayPOSPayment:
        fields.setdefault("status", Status.PUSHED)
        fields.setdefault("p2p_request_id", new_request_id())
        fields.setdefault("pushed_at", care_now())
        return self.make_pos_payment(
            invoice or self.invoice, terminal or self.terminal, **fields
        )

    def closed(self, invoice=None, terminal=None, **fields) -> RazorpayPOSPayment:
        fields.setdefault("status", Status.CANCELLED)
        fields.setdefault("closed_at", care_now())
        return self.pushed(invoice, terminal or self.make_terminal(), **fields)

    def location(self, facility=None, **fields):
        return baker.make(
            FacilityLocation, facility=facility or self.facility, **fields
        )

    # requests

    def config(self, facility=None):
        return self.client.get(
            CONFIG_URL.format((facility or self.facility).external_id)
        )

    def put_config(self, body, facility=None):
        return self.client.put(
            CONFIG_URL.format((facility or self.facility).external_id),
            body,
            format="json",
        )

    def delete_config(self, facility=None):
        return self.client.delete(
            CONFIG_URL.format((facility or self.facility).external_id)
        )

    def terminals(self, facility=None):
        return self.client.get(
            TERMINAL_URL, {"facility": str((facility or self.facility).external_id)}
        )

    def create_terminal(self, **body):
        body.setdefault("facility", str(self.facility.external_id))
        body.setdefault("name", "Billing counter")
        body.setdefault("terminal_type", "android")
        body.setdefault("serial_number", new_serial())
        return self.client.post(TERMINAL_URL, body, format="json")

    def patch_terminal(self, terminal, body):
        return self.client.patch(
            f"{TERMINAL_URL}{terminal.external_id}/", body, format="json"
        )

    def delete_terminal(self, terminal):
        return self.client.delete(f"{TERMINAL_URL}{terminal.external_id}/")

    def create_payment(self, invoice=None, terminal=None, **body):
        body.setdefault("invoice", str((invoice or self.invoice).external_id))
        body.setdefault("terminal", str((terminal or self.terminal).external_id))
        return self.client.post(PAYMENT_URL, body, format="json")

    def payments(self, invoice=None, **params):
        params.setdefault("invoice", str((invoice or self.invoice).external_id))
        return self.client.get(PAYMENT_URL, params)

    def payment(self, row):
        return self.client.get(f"{PAYMENT_URL}{row.external_id}/")

    def refresh(self, row):
        return self.client.post(f"{PAYMENT_URL}{row.external_id}/refresh/")

    def cancel(self, row):
        return self.client.post(f"{PAYMENT_URL}{row.external_id}/cancel/")

    # assertions

    def assert_refusal(self, response, status_code, code, field=None):
        self.assertEqual(response.status_code, status_code, response.content)
        body = response.json()
        self.assertEqual(body["code"], code, body)
        self.assertTrue(body["detail"])
        if field is None:
            self.assertNotIn("field", body)
        else:
            self.assertEqual(body["field"], field)
        return body

    def assert_record(self, data, row=None):
        self.assertEqual(set(data), RECORD_KEYS)
        if row is not None:
            self.assertEqual(data["id"], str(row.external_id))
        return data


# --- the view ---------------------------------------------------------------


class TestTransactions(PosApiTestBase):
    def test_payment_views_hold_no_request_transaction(self):
        row = self.pushed()
        for url in (
            PAYMENT_URL,
            f"{PAYMENT_URL}{row.external_id}/",
            f"{PAYMENT_URL}{row.external_id}/refresh/",
            f"{PAYMENT_URL}{row.external_id}/cancel/",
        ):
            with self.subTest(url):
                self.assertEqual(
                    getattr(resolve(url).func, "_non_atomic_requests", set()),
                    {"default"},
                )

    def test_options_is_not_offered(self):
        # DRF would describe the view from a serializer_class these views lack
        row = self.pushed()
        for url in (
            CONFIG_URL.format(self.facility.external_id),
            TERMINAL_URL,
            f"{TERMINAL_URL}{self.terminal.external_id}/",
            PAYMENT_URL,
            f"{PAYMENT_URL}{row.external_id}/",
        ):
            with self.subTest(url):
                self.assertEqual(self.client.options(url).status_code, 405)

    def test_config_and_terminal_views_stay_atomic(self):
        for url in (
            CONFIG_URL.format(self.facility.external_id),
            TERMINAL_URL,
            f"{TERMINAL_URL}{self.terminal.external_id}/",
        ):
            with self.subTest(url):
                func = resolve(url).func
                self.assertFalse(getattr(func, "_non_atomic_requests", set()))


# --- permissions ------------------------------------------------------------


class TestPermissions(PosApiTestBase):
    def check(self, statuses: str, call):
        """``statuses``: the expected HTTP status for each of ACTORS, in order."""
        expected = [int(code) for code in statuses.split()]
        self.assertEqual(len(expected), len(ACTORS))
        for actor, status_code in zip(ACTORS, expected, strict=True):
            with self.subTest(actor=actor):
                self.as_user(getattr(self, actor))
                response = call(status_code)
                self.assertEqual(response.status_code, status_code, response.content)

    def test_reading_the_config(self):
        self.check(
            "403 200 200 200 200",
            lambda _: self.config(),
        )

    def test_the_config_says_what_the_user_may_do(self):
        expected = {
            "reader": (False, False, False),
            "writer": (True, False, False),
            "admin": (False, True, False),
            "superuser": (True, True, True),
        }
        for actor, (collect, terminals, credentials) in expected.items():
            with self.subTest(actor=actor):
                self.as_user(getattr(self, actor))
                permissions = self.config().json()["permissions"]
                self.assertEqual(
                    permissions,
                    {
                        "can_collect": collect,
                        "can_manage_terminals": terminals,
                        "can_manage_credentials": credentials,
                    },
                )

    def test_setting_credentials(self):
        self.check(
            "403 403 403 403 200",
            lambda _: self.put_config(
                {"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY}
            ),
        )

    def test_removing_credentials(self):
        RazorpayPOSConfig.objects.create(
            facility=self.facility, username="facility-user", api_key=FAKE_OVERRIDE_KEY
        )
        self.check(
            "403 403 403 403 204",
            lambda _: self.delete_config(),
        )

    def test_listing_terminals(self):
        self.check(
            "403 403 200 200 200",
            lambda _: self.terminals(),
        )

    def test_registering_a_terminal(self):
        self.check(
            "403 403 403 201 201",
            lambda _: self.create_terminal(),
        )
        self.assertEqual(
            RazorpayPOSTerminal.objects.filter(facility=self.facility).count(), 3
        )

    def test_changing_a_terminal(self):
        self.check(
            "403 403 403 200 200",
            lambda _: self.patch_terminal(self.terminal, {"name": "Renamed"}),
        )

    def test_removing_a_terminal(self):
        self.check(
            "403 403 403 204 204",
            lambda _: self.delete_terminal(self.make_terminal()),
        )

    def test_a_manager_of_another_facility_cannot_touch_these_terminals(self):
        other = self.other_facility()
        stranger = self.user_with(
            other.default_internal_organization, [UPDATE_FACILITY]
        )
        self.as_user(stranger)

        self.assertEqual(self.terminals().status_code, 403)
        self.assertEqual(self.create_terminal().status_code, 403)
        self.assertEqual(
            self.patch_terminal(self.terminal, {"name": "x"}).status_code, 403
        )
        self.assertEqual(self.delete_terminal(self.terminal).status_code, 403)
        self.terminal.refresh_from_db()
        self.assertFalse(self.terminal.deleted)

    def test_starting_a_payment(self):
        def call(expected):
            if expected == CREATED:
                self.accept_push()
            return self.create_payment(
                self.make_invoice("INV-PERM", Decimal(10)), self.make_terminal()
            )

        self.check(
            "403 403 201 403 201",
            call,
        )
        self.assertEqual(RazorpayPOSPayment.objects.count(), 2)

    def test_listing_payments(self):
        self.closed()
        # create, refresh and cancel answer with the payment: a collector sees it
        self.check(
            "403 200 200 403 200",
            lambda _: self.payments(),
        )

    def test_reading_a_payment(self):
        row = self.closed()
        self.check(
            "403 200 200 403 200",
            lambda _: self.payment(row),
        )

    def test_refreshing_a_payment(self):
        # closed and not watched: nothing to ask the vendor
        row = self.closed()
        self.check(
            "403 403 200 403 200",
            lambda _: self.refresh(row),
        )

    def test_cancelling_a_payment(self):
        row = self.closed()
        self.check(
            "403 403 200 403 200",
            lambda _: self.cancel(row),
        )

    def test_a_refused_cashier_changes_nothing(self):
        row = self.pushed()
        self.as_user(self.reader)

        self.assertEqual(self.cancel(row).status_code, 403)
        self.assertEqual(self.refresh(row).status_code, 403)

        after = RazorpayPOSPayment.objects.get(pk=row.pk)
        self.assertEqual(after.status, Status.PUSHED)
        self.assertEqual(after.modified_date, row.modified_date)


# --- the app key ------------------------------------------------------------


class TestTheKey(PosApiTestBase):
    @contextmanager
    def every_log(self):
        with self.assertLogs(level=logging.DEBUG) as captured:
            # assertLogs fails a block that logs nothing at all
            logging.getLogger(__name__).debug("capturing")
            yield captured

    def logged_text(self, captured) -> str:
        formatter = logging.Formatter("%(name)s %(message)s")
        return "\n".join(formatter.format(record) for record in captured.records)

    def assert_no_key(self, text, *keys):
        for key in keys or (FAKE_OVERRIDE_KEY, FAKE_OTHER_OVERRIDE_KEY, FAKE_API_KEY):
            self.assertNotIn(key, text)

    def test_no_response_carries_the_key(self):
        responses = [
            self.put_config(
                {
                    "username": "facility-user",
                    "api_key": FAKE_OVERRIDE_KEY,
                    "org_code": "FAKEORG",
                }
            ),
            self.config(),
            self.terminals(),
            self.create_terminal(),
        ]
        self.accept_push()
        responses.append(self.create_payment())
        responses.append(self.payments())
        for response in responses:
            with self.subTest(response.request["PATH_INFO"]):
                self.assertLess(response.status_code, 300, response.content)
                self.assert_no_key(response.content.decode())

        override = self.config().json()["override"]
        self.assertEqual(
            set(override), {"username", "org_code", "has_api_key", "modified_date"}
        )
        self.assertEqual(override["username"], "facility-user")
        self.assertEqual(override["org_code"], "FAKEORG")
        self.assertTrue(override["has_api_key"])
        self.assertEqual(
            RazorpayPOSConfig.objects.get(facility=self.facility).api_key,
            FAKE_OVERRIDE_KEY,
        )

    def test_only_superusers_see_the_override(self):
        RazorpayPOSConfig.objects.create(
            facility=self.facility, username="facility-user", api_key=FAKE_OVERRIDE_KEY
        )
        for actor in ("reader", "writer", "admin"):
            with self.subTest(actor):
                self.as_user(getattr(self, actor))
                data = self.config().json()
                self.assertIsNone(data["override"])
                self.assertEqual(data["credential_source"], "facility")
                self.assertNotIn("facility-user", str(data))

    def test_a_refused_body_never_repeats_the_key(self):
        bodies = [
            {"username": "", "api_key": FAKE_OVERRIDE_KEY},
            {
                "username": "facility-user",
                "api_key": FAKE_OVERRIDE_KEY,
                "appKey": FAKE_OVERRIDE_KEY,
            },
            {"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY + "x" * 300},
            {"username": ["facility-user"], "api_key": FAKE_OVERRIDE_KEY},
            {
                "username": "facility-user",
                "api_key": FAKE_OVERRIDE_KEY,
                "org_code": "X" * 40,
            },
            [{"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY}],
        ]
        for body in bodies:
            with self.subTest(body=str(body)[:40]), self.every_log() as captured:
                response = self.put_config(body)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertTrue(response.json()["errors"])
                self.assert_no_key(response.content.decode())
                self.assert_no_key(self.logged_text(captured))
                for error in response.json()["errors"]:
                    self.assertNotIn("input", error)
                    self.assertNotIn("ctx", error)
        self.assertFalse(RazorpayPOSConfig._base_manager.exists())  # noqa: SLF001

        self.as_user(self.admin)
        refused = self.put_config({"username": "u", "api_key": FAKE_OVERRIDE_KEY})
        self.assertEqual(refused.status_code, 403)
        self.assert_no_key(refused.content.decode())

    @override_settings(AUDIT_LOG_ENABLED=True)
    def test_the_audit_log_never_sees_the_key(self):
        model = "care_razorpay.RazorpayPOSConfig"

        with self.every_log() as created:
            response = self.put_config(
                {"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY}
            )
        self.assertEqual(response.status_code, 200, response.content)
        created_text = self.logged_text(created)
        # the receivers did run: the insert is in the audit log, without values
        self.assertIn(f"|{model}|", created_text)
        self.assert_no_key(created_text)

        stored = RazorpayPOSConfig.objects.get(facility=self.facility)
        with self.every_log() as changed:
            response = self.put_config(
                {
                    "username": "facility-user-2",
                    "api_key": FAKE_OTHER_OVERRIDE_KEY,
                    "org_code": "FAKEORG",
                }
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_no_key(self.logged_text(changed))
        changed_row = RazorpayPOSConfig.objects.get(pk=stored.pk)
        self.assertEqual(changed_row.username, "facility-user-2")
        self.assertEqual(changed_row.api_key, FAKE_OTHER_OVERRIDE_KEY)
        self.assertGreater(changed_row.modified_date, stored.modified_date)

        with self.every_log() as removed:
            response = self.delete_config()
        self.assertEqual(response.status_code, 204, response.content)
        removed_text = self.logged_text(removed)
        self.assertIn(f"|{model}|", removed_text)
        self.assert_no_key(removed_text)
        self.assertFalse(RazorpayPOSConfig._base_manager.exists())  # noqa: SLF001


# --- config -----------------------------------------------------------------


class TestConfig(PosApiTestBase):
    def test_the_shape(self):
        data = self.config().json()

        self.assertEqual(set(data), CONFIG_KEYS)
        self.assertEqual(data["facility"], str(self.facility.external_id))
        self.assertEqual(data["payment_timeout_seconds"], 150)
        self.assertIsNone(data["override"])

    def test_nothing_is_configured_with_every_setting_empty(self):
        self.pos_settings(**POS_SETTINGS)

        data = self.config().json()

        self.assertFalse(data["configured"])
        self.assertIsNone(data["credential_source"])
        self.assertFalse(data["deployment_configured"])
        response = self.create_payment()
        self.assert_refusal(response, 400, pos.POS_NOT_CONFIGURED)
        self.assertEqual(self.terminals().status_code, 200)

    def test_the_deployment_credentials_are_the_default(self):
        data = self.config().json()

        self.assertTrue(data["configured"])
        self.assertEqual(data["credential_source"], "deployment")
        self.assertTrue(data["deployment_configured"])

    def test_the_facility_credentials_win(self):
        response = self.put_config(
            {"username": " facility-user ", "api_key": FAKE_OVERRIDE_KEY}
        )

        data = response.json()
        self.assertEqual(data["credential_source"], "facility")
        self.assertTrue(data["configured"])
        self.assertEqual(data["override"]["username"], "facility-user")
        self.assertEqual(data["override"]["org_code"], "")

    def test_the_first_save_needs_the_key(self):
        for body in ({"username": "facility-user"}, {"username": "u", "api_key": " "}):
            with self.subTest(body):
                response = self.put_config(body)
                self.assert_refusal(response, 400, "api_key_required", field="api_key")
        self.assertFalse(RazorpayPOSConfig.objects.exists())

    def test_leaving_the_key_out_keeps_it(self):
        self.put_config(
            {"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY, "org_code": "A"}
        )

        response = self.put_config({"username": "renamed", "org_code": "B"})

        self.assertEqual(response.status_code, 200, response.content)
        row = RazorpayPOSConfig.objects.get(facility=self.facility)
        self.assertEqual(
            (row.username, row.org_code, row.api_key),
            ("renamed", "B", FAKE_OVERRIDE_KEY),
        )
        self.assertEqual(row.updated_by, self.superuser)

    def test_removing_the_override_falls_back_to_the_deployment(self):
        self.put_config({"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY})

        response = self.delete_config()

        self.assertEqual(response.status_code, 204)
        self.assertFalse(RazorpayPOSConfig._base_manager.exists())  # noqa: SLF001
        self.assertEqual(self.config().json()["credential_source"], "deployment")
        self.assertEqual(self.delete_config().status_code, 204)

    def test_a_soft_deleted_leftover_does_not_block_a_new_override(self):
        leftover = RazorpayPOSConfig.objects.create(
            facility=self.facility, username="old", api_key=FAKE_OTHER_OVERRIDE_KEY
        )
        RazorpayPOSConfig.objects.filter(pk=leftover.pk).update(deleted=True)

        response = self.put_config(
            {"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY}
        )

        self.assertEqual(response.status_code, 200, response.content)
        rows = RazorpayPOSConfig._base_manager.all()  # noqa: SLF001
        self.assertEqual([row.username for row in rows], ["facility-user"])

    def test_payments_in_progress_block_credential_changes(self):
        self.put_config({"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY})
        self.pushed()

        put = self.put_config(
            {"username": "renamed", "api_key": FAKE_OTHER_OVERRIDE_KEY}
        )
        delete = self.delete_config()

        self.assert_refusal(put, 409, "pos_payments_in_flight")
        self.assert_refusal(delete, 409, "pos_payments_in_flight")
        row = RazorpayPOSConfig.objects.get(facility=self.facility)
        self.assertEqual(
            (row.username, row.api_key), ("facility-user", FAKE_OVERRIDE_KEY)
        )

    def test_closed_payments_still_watched_do_not_block(self):
        self.closed(watch_until=care_now() + timedelta(minutes=10))
        elsewhere = self.other_facility()
        self.make_pos_payment(
            baker.make(
                Invoice,
                facility=elsewhere,
                patient=self.patient,
                account=baker.make(
                    "emr.Account", facility=elsewhere, patient=self.patient
                ),
                status=InvoiceStatusOptions.issued.value,
                total_gross=Decimal(10),
                number="INV-ELSEWHERE",
            ),
            self.make_terminal(facility=elsewhere),
            status=Status.PUSHED,
            p2p_request_id=new_request_id(),
        )

        response = self.put_config(
            {"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY}
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.delete_config().status_code, 204)

    def test_an_expired_hold_does_not_block(self):
        self.pushed(pushed_at=ago(601))

        response = self.put_config(
            {"username": "facility-user", "api_key": FAKE_OVERRIDE_KEY}
        )

        self.assertEqual(response.status_code, 200, response.content)

    def test_active_terminals_are_counted(self):
        self.make_terminal()
        self.make_terminal(is_active=False)
        self.make_terminal(facility=self.other_facility())

        self.assertEqual(self.config().json()["active_terminal_count"], 2)

    def test_an_unknown_facility_is_404(self):
        response = self.client.get(CONFIG_URL.format("not-a-facility"))
        self.assertEqual(response.status_code, 404)
        response = self.client.get(CONFIG_URL.format(self.invoice.external_id))
        self.assertEqual(response.status_code, 404)

    def test_no_pos_setting_is_required(self):
        self.assertFalse(
            [name for name in REQUIRED_SETTINGS if name.startswith("RAZORPAY_POS_")]
        )


# --- terminals --------------------------------------------------------------


class TestTerminals(PosApiTestBase):
    def test_a_registered_terminal(self):
        parent = self.location(name="Ground floor")
        location = self.location(name="OPD billing", parent=parent)

        response = self.create_terminal(
            name=" Counter 1 ",
            serial_number="0000001234",
            location=str(location.external_id),
        )

        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual(set(data), TERMINAL_KEYS)
        terminal = RazorpayPOSTerminal.objects.get(external_id=data["id"])
        self.assertEqual(
            data,
            {
                "id": str(terminal.external_id),
                "name": "Counter 1",
                "terminal_type": "android",
                "serial_last4": "1234",
                "location": {
                    "id": str(location.external_id),
                    "name": "OPD billing",
                    "parent_name": "Ground floor",
                },
                "is_active": True,
                "busy": False,
                "modes": ["ALL", "CARD", "UPI", "BHARATQR"],
                "serial_number": "0000001234",
                "account_label": "",
            },
        )
        self.assertEqual(terminal.created_by, self.superuser)

    def test_a_soundbox_takes_upi_only(self):
        response = self.create_terminal(terminal_type="soundbox")

        self.assertEqual(response.json()["modes"], ["UPI"])

    def test_a_serial_is_registered_once_whatever_its_case(self):
        self.assertEqual(self.create_terminal(serial_number="ABC123").status_code, 201)

        for serial, facility in (
            ("abc123", self.facility),
            ("ABC123", self.other_facility()),
        ):
            with self.subTest(serial):
                response = self.create_terminal(
                    serial_number=serial, facility=str(facility.external_id)
                )
                self.assert_refusal(
                    response, 400, "terminal_serial_exists", field="serial_number"
                )
        soundbox = self.create_terminal(
            serial_number="abc123", terminal_type="soundbox"
        )
        self.assertEqual(soundbox.status_code, 201, soundbox.content)

    def test_a_removed_terminal_frees_its_serial(self):
        terminal = self.make_terminal(serial="REUSED01")

        self.assertEqual(self.delete_terminal(terminal).status_code, 204)

        terminal.refresh_from_db()
        self.assertTrue(terminal.deleted)
        self.assertEqual(terminal.updated_by, self.superuser)
        response = self.create_terminal(serial_number="reused01")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(self.patch_terminal(terminal, {"name": "x"}).status_code, 404)

    def test_serial_number_and_type_cannot_change(self):
        for body in (
            {"serial_number": "CHANGED01"},
            {"terminal_type": "soundbox"},
            {"facility": str(self.other_facility().external_id)},
        ):
            with self.subTest(body):
                response = self.patch_terminal(self.terminal, body)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(
                    response.json()["errors"][0]["type"], "extra_forbidden"
                )
        before = (self.terminal.serial_number, self.terminal.terminal_type)
        self.terminal.refresh_from_db()
        self.assertEqual(
            (self.terminal.serial_number, self.terminal.terminal_type), before
        )

    def test_a_serial_the_vendor_cannot_take_is_refused(self):
        for serial in (f"{FAKE_SERIAL}|ezetap_android", "", "has space", "x" * 65):
            with self.subTest(serial):
                response = self.create_terminal(serial_number=serial)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["errors"][0]["loc"], ["serial_number"])

    def test_collectors_see_active_terminals_without_serials(self):
        inactive = self.make_terminal(is_active=False)
        self.as_user(self.writer)

        data = self.terminals().json()

        self.assertEqual(
            [row["id"] for row in data["results"]], [str(self.terminal.external_id)]
        )
        self.assertEqual(
            set(data["results"][0]), TERMINAL_KEYS - MANAGER_ONLY_TERMINAL_KEYS
        )

        self.as_user(self.admin)
        managed = self.terminals().json()["results"]
        self.assertEqual(
            {row["id"] for row in managed},
            {str(self.terminal.external_id), str(inactive.external_id)},
        )
        self.assertEqual(set(managed[0]), TERMINAL_KEYS)

    def test_the_account_label_is_for_superusers(self):
        self.as_user(self.admin)
        response = self.create_terminal(account_label="TID-A")
        self.assert_refusal(
            response, 403, "account_label_forbidden", field="account_label"
        )
        self.assertEqual(RazorpayPOSTerminal.objects.count(), 1)

        labelled = self.make_terminal(account_label="TID-A")
        refused = self.patch_terminal(labelled, {"account_label": "TID-B"})
        self.assert_refusal(
            refused, 403, "account_label_forbidden", field="account_label"
        )
        same = self.patch_terminal(labelled, {"account_label": "TID-A", "name": "Kept"})
        self.assertEqual(same.status_code, 200, same.content)

        self.as_user(self.superuser)
        changed = self.patch_terminal(labelled, {"account_label": "TID-B"})
        self.assertEqual(changed.json()["account_label"], "TID-B")
        labelled.refresh_from_db()
        self.assertEqual((labelled.account_label, labelled.name), ("TID-B", "Kept"))

    def test_the_location_must_be_the_facilitys(self):
        foreign = self.location(facility=self.other_facility())

        response = self.create_terminal(location=str(foreign.external_id))
        self.assert_refusal(
            response, 400, "location_facility_mismatch", field="location"
        )
        response = self.create_terminal(location=str(self.facility.external_id))
        self.assert_refusal(response, 400, "location_not_found", field="location")
        response = self.patch_terminal(
            self.terminal, {"location": str(foreign.external_id)}
        )
        self.assert_refusal(
            response, 400, "location_facility_mismatch", field="location"
        )

    def test_only_what_is_sent_changes(self):
        location = self.location(name="Counter area")
        self.terminal.location = location
        self.terminal.save()

        response = self.patch_terminal(self.terminal, {"is_active": False})

        self.assertEqual(response.status_code, 200, response.content)
        self.terminal.refresh_from_db()
        self.assertFalse(self.terminal.is_active)
        self.assertEqual(self.terminal.location, location)
        self.assertEqual(self.terminal.updated_by, self.superuser)

        response = self.patch_terminal(self.terminal, {"location": None})
        self.assertIsNone(response.json()["location"])
        self.terminal.refresh_from_db()
        self.assertIsNone(self.terminal.location)
        self.assertFalse(self.terminal.is_active)

    def test_a_terminal_in_use_cannot_be_removed(self):
        blocker = self.pushed(invoice=self.make_invoice("INV-HELD"))

        response = self.delete_terminal(self.terminal)

        body = self.assert_refusal(response, 409, pos.TERMINAL_BUSY, field="terminal")
        self.assertIn("INV-HELD", body["detail"])
        self.assert_record(body["payment"], blocker)
        self.terminal.refresh_from_db()
        self.assertFalse(self.terminal.deleted)

    def test_a_manager_who_cannot_see_payments_is_told_only_that_it_is_in_use(self):
        self.pushed(invoice=self.make_invoice("INV-HELD"))
        self.as_user(self.admin)

        response = self.delete_terminal(self.terminal)

        body = self.assert_refusal(response, 409, pos.TERMINAL_BUSY, field="terminal")
        self.assertNotIn("payment", body)
        self.assertNotIn("INV-HELD", body["detail"])

    def test_only_a_superuser_removes_a_labelled_terminal(self):
        # registering it again would drop the label
        labelled = self.make_terminal(account_label="TID-A")
        self.as_user(self.admin)

        response = self.delete_terminal(labelled)

        self.assert_refusal(
            response, 403, "account_label_forbidden", field="account_label"
        )
        labelled.refresh_from_db()
        self.assertFalse(labelled.deleted)
        self.assertEqual(self.delete_terminal(self.make_terminal()).status_code, 204)

        self.as_user(self.superuser)
        self.assertEqual(self.delete_terminal(labelled).status_code, 204)

    def test_busy_follows_the_payments_holding_a_terminal(self):
        self.pushed()
        idle = self.make_terminal()

        busy = {row["id"]: row["busy"] for row in self.terminals().json()["results"]}

        self.assertEqual(
            busy,
            {str(self.terminal.external_id): True, str(idle.external_id): False},
        )
        # past the hard cap the clock frees it, with nothing polling
        RazorpayPOSPayment.objects.update(pushed_at=ago(601))
        busy = {row["id"]: row["busy"] for row in self.terminals().json()["results"]}
        self.assertFalse(busy[str(self.terminal.external_id)])

    def test_the_facility_is_required(self):
        response = self.client.get(TERMINAL_URL)
        self.assert_refusal(response, 400, "invalid_request", field="facility")
        response = self.client.get(
            TERMINAL_URL, {"facility": str(self.invoice.external_id)}
        )
        self.assertEqual(response.status_code, 404)


# --- payments: create ---------------------------------------------------------


class TestPaymentCreate(PosApiTestBase):
    def test_a_push_the_vendor_took(self):
        request_id = self.accept_push()

        response = self.create_payment(amount="40.50")

        self.assertEqual(response.status_code, 201, response.content)
        data = self.assert_record(response.json())
        row = RazorpayPOSPayment.objects.get(external_id=data["id"])
        self.assertEqual(row.p2p_request_id, request_id)
        self.assertEqual(
            {key: data[key] for key in ("invoice_id", "invoice_number", "terminal")},
            {
                "invoice_id": str(self.invoice.external_id),
                "invoice_number": "INV-API",
                "terminal": {
                    "id": str(self.terminal.external_id),
                    "name": self.terminal.name,
                    "terminal_type": "android",
                },
            },
        )
        self.assertEqual(
            {
                key: data[key]
                for key in (
                    "amount",
                    "mode",
                    "status",
                    "vendor_stage",
                    "error_code",
                    "paid_amount",
                    "reconciliation_id",
                    "txn",
                    "needs_review",
                    "cancel_source",
                    "can_cancel",
                    "vendor_reachable",
                )
            },
            {
                "amount": "40.50",
                "mode": "ALL",
                "status": "pushed",
                "vendor_stage": None,
                "error_code": "",
                "paid_amount": None,
                "reconciliation_id": None,
                "txn": None,
                "needs_review": False,
                "cancel_source": None,
                "can_cancel": True,
                "vendor_reachable": True,
            },
        )
        self.assertEqual(
            data["created_by"],
            {
                "id": str(self.superuser.external_id),
                "name": self.superuser.full_name or self.superuser.username,
            },
        )
        self.assertEqual(
            parse_datetime(data["timeout_at"]),
            row.pushed_at + timedelta(seconds=150),
        )
        self.assertEqual(parse_datetime(data["pushed_at"]), row.pushed_at)
        self.assertEqual(self.sent_body()["amount"], "40.50")

    def test_no_amount_asks_for_the_outstanding(self):
        self.make_reconciliation(self.invoice, Decimal("30.25"), reference="cash-1")
        self.accept_push()

        response = self.create_payment(mode="CARD")

        self.assertEqual(response.json()["amount"], "69.75")
        self.assertEqual(response.json()["mode"], "CARD")

    def test_a_refused_amount(self):
        for amount, code in (
            ("0", pos.AMOUNT_INVALID),
            ("0.00", pos.AMOUNT_INVALID),
            ("12.345", pos.AMOUNT_INVALID),
            ("abc", pos.AMOUNT_INVALID),
            ("100.01", pos.AMOUNT_EXCEEDS_OUTSTANDING),
        ):
            with self.subTest(amount):
                response = self.create_payment(amount=amount)
                body = self.assert_refusal(response, 400, code, field="amount")
                self.assertNotIn("payment", body)
        self.assertFalse(RazorpayPOSPayment.objects.exists())

    def test_a_mode_the_terminal_does_not_take(self):
        soundbox = self.make_terminal(terminal_type="soundbox")

        response = self.create_payment(terminal=soundbox, mode="CARD")

        self.assert_refusal(response, 400, pos.MODE_NOT_SUPPORTED, field="mode")

    def test_an_inactive_terminal(self):
        response = self.create_payment(terminal=self.make_terminal(is_active=False))

        self.assert_refusal(response, 400, pos.TERMINAL_INACTIVE, field="terminal")

    def test_a_body_that_does_not_parse(self):
        response = self.client.post(
            PAYMENT_URL, {"invoice": str(self.invoice.external_id)}, format="json"
        )

        self.assertEqual(response.status_code, 400)
        errors = response.json()["errors"]
        self.assertEqual([error["loc"] for error in errors], [["terminal"]])
        self.assertEqual(set(errors[0]), {"type", "loc", "msg"})

    def test_unknown_invoice_and_terminal(self):
        response = self.client.post(
            PAYMENT_URL,
            {
                "invoice": str(self.terminal.external_id),
                "terminal": str(self.terminal.external_id),
            },
            format="json",
        )
        self.assert_refusal(response, 404, "invoice_not_found", field="invoice")
        response = self.client.post(
            PAYMENT_URL,
            {
                "invoice": str(self.invoice.external_id),
                "terminal": str(self.invoice.external_id),
            },
            format="json",
        )
        self.assert_refusal(response, 404, pos.TERMINAL_NOT_FOUND, field="terminal")
        removed = self.make_terminal()
        removed.delete()
        response = self.create_payment(terminal=removed)
        self.assert_refusal(response, 404, pos.TERMINAL_NOT_FOUND, field="terminal")

    def test_a_terminal_of_another_facility(self):
        other = self.other_facility()
        # whatever its state, it is not found
        for foreign in (
            self.make_terminal(facility=other),
            self.make_terminal(facility=other, is_active=False),
        ):
            with self.subTest(is_active=foreign.is_active):
                response = self.create_payment(terminal=foreign)

                self.assert_refusal(
                    response, 404, pos.TERMINAL_NOT_FOUND, field="terminal"
                )
        self.assertFalse(RazorpayPOSPayment.objects.exists())

    def test_a_busy_terminal_names_its_invoice_and_embeds_the_payment(self):
        blocker = self.pushed(invoice=self.make_invoice("INV-BLOCK"))

        response = self.create_payment()

        body = self.assert_refusal(response, 409, pos.TERMINAL_BUSY, field="terminal")
        self.assertIn("INV-BLOCK", body["detail"])
        payment = self.assert_record(body["payment"], blocker)
        self.assertEqual(payment["invoice_number"], "INV-BLOCK")
        self.assertEqual(payment["status"], "pushed")
        self.assertEqual(RazorpayPOSPayment.objects.count(), 1)

    def test_an_invoice_with_a_payment_in_progress(self):
        blocker = self.pushed(terminal=self.make_terminal())

        response = self.create_payment()

        body = self.assert_refusal(response, 409, pos.INVOICE_BUSY)
        self.assert_record(body["payment"], blocker)
        self.assertEqual(RazorpayPOSPayment.objects.count(), 1)

    def test_an_unrecorded_payment_blocks_the_invoice(self):
        unrecorded = self.closed(
            status=Status.FAILED,
            error_code=pos.SETTLEMENT_FAILED,
            txn_id=FAKE_TXN_ID,
            vendor_data={"txn_id": FAKE_TXN_ID, "card_last4": "4242"},
        )

        response = self.create_payment()

        body = self.assert_refusal(response, 409, pos.UNRECORDED_PAYMENT)
        payment = self.assert_record(body["payment"], unrecorded)
        self.assertEqual(payment["txn"]["txn_id"], FAKE_TXN_ID)
        self.assertEqual(RazorpayPOSPayment.objects.count(), 1)

    def test_an_open_scan_and_pay_order(self):
        message = "Invoice has an active payment link and cannot be changed."
        with patch.object(
            pos.abdm_compat, "scan_pay_blocked_message", return_value=message
        ):
            response = self.create_payment()

        body = self.assert_refusal(response, 409, pos.ABDM_ORDER_OPEN)
        self.assertEqual(body["detail"], message)
        self.assertFalse(RazorpayPOSPayment.objects.exists())

    def test_a_refusal_by_the_vendor_is_422_with_the_failed_payment(self):
        self.vendor_answers(LIVE_PAY_DEVICE_BUSY)

        response = self.create_payment()

        body = self.assert_refusal(response, 422, "terminal_busy_at_vendor")
        payment = self.assert_record(body["payment"])
        self.assertEqual(
            (payment["status"], payment["error_code"]),
            ("failed", "terminal_busy_at_vendor"),
        )
        self.assertFalse(payment["can_cancel"])
        # nothing is held: the next attempt can go straight away
        self.accept_push()
        self.assertEqual(self.create_payment().status_code, 201)

    def test_a_push_that_never_left_is_503(self):
        self.vendor_answers(requests.ConnectTimeout())

        response = self.create_payment()

        body = self.assert_refusal(response, 503, pos.VENDOR_UNREACHABLE)
        self.assertEqual(body["payment"]["status"], "failed")
        self.assertEqual(body["payment"]["error_code"], pos.VENDOR_UNREACHABLE)

    def test_a_push_that_may_have_landed_is_201_and_unknown(self):
        self.vendor_answers(requests.ReadTimeout())

        response = self.create_payment()

        self.assertEqual(response.status_code, 201, response.content)
        data = self.assert_record(response.json())
        self.assertEqual(
            (data["status"], data["error_code"], data["needs_review"]),
            ("unknown", pos.PUSH_UNCONFIRMED, True),
        )
        self.assertFalse(data["can_cancel"])

    def test_a_locked_invoice_is_423_without_a_code(self):
        with InvoiceLock(self.invoice):
            response = self.create_payment()

        self.assertEqual(response.status_code, 423)
        self.assertEqual(set(response.json()), {"detail"})
        self.assertFalse(RazorpayPOSPayment.objects.exists())

    def test_an_invoice_with_nothing_to_collect(self):
        self.make_reconciliation(self.invoice, Decimal(100), reference="cash-all")

        response = self.create_payment()

        self.assert_refusal(response, 400, pos.INVOICE_NOT_COLLECTIBLE)


# --- payments: list and read --------------------------------------------------


class TestPaymentList(PosApiTestBase):
    def test_the_list_says_what_can_be_collected(self):
        self.make_reconciliation(self.invoice, Decimal(30), reference="cash-1")
        old = self.closed(status=Status.FAILED, error_code=pos.PAYMENT_DECLINED)
        active = self.pushed()

        data = self.payments().json()

        self.assertEqual(set(data), LIST_KEYS)
        self.assertEqual(data["count"], 2)
        self.assertEqual(
            [row["id"] for row in data["results"]],
            [str(active.external_id), str(old.external_id)],
        )
        for row in data["results"]:
            self.assert_record(row)
        self.assertEqual(data["outstanding"], "70.00")
        self.assertEqual(data["active_payment_id"], str(active.external_id))
        self.assertIsNone(data["blocked_code"])

    def test_an_unrecorded_payment_blocks_the_form(self):
        self.closed(
            status=Status.FAILED, error_code=pos.SETTLEMENT_FAILED, txn_id=FAKE_TXN_ID
        )

        data = self.payments().json()

        self.assertEqual(data["blocked_code"], pos.UNRECORDED_PAYMENT)
        self.assertIsNone(data["active_payment_id"])

    def test_an_open_scan_and_pay_order_blocks_the_form(self):
        with patch.object(pos.abdm_compat, "scan_pay_order_open", return_value=True):
            data = self.payments().json()

        self.assertEqual(data["blocked_code"], pos.ABDM_ORDER_OPEN)

    def test_the_outstanding_is_never_negative(self):
        self.make_reconciliation(self.invoice, Decimal(150), reference="over")
        self.assertEqual(self.payments().json()["outstanding"], "0.00")

    def test_a_hold_that_ran_out_is_not_the_active_payment(self):
        held = self.pushed(pushed_at=ago(601))

        data = self.payments().json()

        self.assertIsNone(data["active_payment_id"])
        self.assertEqual(data["results"][0]["id"], str(held.external_id))
        self.assertEqual(data["results"][0]["status"], "expired")
        self.assertEqual(data["results"][0]["error_code"], pos.EXPIRED_UNCONFIRMED)

    def test_the_latest_five_unless_asked(self):
        rows = [self.closed() for _ in range(7)]

        data = self.payments().json()
        self.assertEqual(data["count"], 7)
        self.assertEqual(len(data["results"]), 5)
        self.assertEqual(data["results"][0]["id"], str(rows[-1].external_id))
        self.assertEqual(len(self.payments(limit=2).json()["results"]), 2)
        for limit in ("0", "51", "many"):
            with self.subTest(limit):
                response = self.payments(limit=limit)
                self.assert_refusal(response, 400, "invalid_request", field="limit")

    def test_the_invoice_is_required(self):
        response = self.client.get(PAYMENT_URL)
        self.assert_refusal(response, 400, "invalid_request", field="invoice")
        response = self.client.get(PAYMENT_URL, {"invoice": "not-an-id"})
        self.assert_refusal(response, 400, "invalid_request", field="invoice")
        response = self.client.get(
            PAYMENT_URL, {"invoice": str(self.terminal.external_id)}
        )
        self.assertEqual(response.status_code, 404)


class TestPaymentRead(PosApiTestBase):
    def test_get_never_asks_the_vendor_or_changes_the_payment(self):
        # past the auto-cancel point and the hard cap: a refresh would act on it
        row = self.pushed(pushed_at=ago(700))

        response = self.payment(row)

        self.assertEqual(response.status_code, 200)
        data = self.assert_record(response.json(), row)
        self.assertEqual(data["status"], "pushed")
        after = RazorpayPOSPayment.objects.get(pk=row.pk)
        self.assertEqual(
            (after.status, after.modified_date, after.last_polled_at),
            (Status.PUSHED, row.modified_date, None),
        )

    def test_a_paid_payment_shows_its_transaction(self):
        reconciliation = self.make_reconciliation(self.invoice, reference=FAKE_TXN_ID)
        row = self.closed(
            status=Status.PAID,
            txn_id=FAKE_TXN_ID,
            paid_amount=Decimal(100),
            method="ccca",
            reconciliation=reconciliation,
            vendor_message_code="P2P_DEVICE_TXN_DONE",
            vendor_data={
                "txn_id": FAKE_TXN_ID,
                "rrn": "RR0000001",
                "card_brand": "VISA",
                "card_last4": "4242",
                "abstract_status": "SUCCESS",
            },
        )

        data = self.payment(row).json()

        self.assertEqual(data["vendor_stage"], "done")
        self.assertEqual(data["paid_amount"], "100.00")
        self.assertEqual(data["method"], "ccca")
        self.assertEqual(data["reconciliation_id"], str(reconciliation.external_id))
        self.assertEqual(set(data["txn"]), TXN_KEYS)
        self.assertEqual(
            {key: value for key, value in data["txn"].items() if value},
            {
                "txn_id": FAKE_TXN_ID,
                "rrn": "RR0000001",
                "card_brand": "VISA",
                "card_last4": "4242",
            },
        )
        self.assertNotIn("SUCCESS", str(data))

        PaymentReconciliation.objects.filter(pk=reconciliation.pk).update(
            status=PaymentReconciliationStatusOptions.cancelled.value
        )
        self.assertIsNone(self.payment(row).json()["reconciliation_id"])

    def test_an_unknown_payment_is_404(self):
        for key in ("not-an-id", self.invoice.external_id):
            with self.subTest(key):
                response = self.client.get(f"{PAYMENT_URL}{key}/")
                self.assertEqual(response.status_code, 404)


# --- payments: refresh and cancel ---------------------------------------------


class TestPaymentActions(PosApiTestBase):
    def test_refresh_asks_the_vendor_once_in_a_while(self):
        row = self.pushed()
        self.vendor_answers({**LIVE_STATUS_WAITING, "p2pRequestId": row.p2p_request_id})

        first = self.refresh(row)
        second = self.refresh(row)

        self.assertEqual(first.status_code, 200, first.content)
        data = self.assert_record(first.json(), row)
        self.assertEqual((data["status"], data["vendor_stage"]), ("pushed", "received"))
        self.assertEqual(second.json()["vendor_stage"], "received")
        self.assertEqual(self.vendor_post.call_count, 1)
        self.assertNotIn(FAKE_USERNAME, first.content.decode())

    def test_refresh_records_a_payment_made_on_the_terminal(self):
        row = self.pushed()
        self.vendor_answers(
            doc_authorized_body(
                row.reference, row.p2p_request_id, amount=100.0, amountOriginal=100.0
            )
        )

        data = self.refresh(row).json()

        self.assertEqual(data["status"], "paid")
        self.assertEqual(data["paid_amount"], "100.00")
        self.assertIsNotNone(data["reconciliation_id"])
        self.assertEqual(data["txn"]["txn_id"], FAKE_TXN_ID)
        self.assertEqual(data["txn"]["card_last4"], "4242")
        self.assertFalse(data["can_cancel"])
        text = str(data)
        for value in SENSITIVE_VALUES.values():
            self.assertNotIn(value, text)

    def test_cancel_is_idempotent(self):
        row = self.pushed()
        self.vendor_answers(
            {**LIVE_CANCEL_ACCEPTED, "p2pRequestId": row.p2p_request_id}
        )

        first = self.cancel(row)
        second = self.cancel(row)

        self.assertEqual(first.status_code, 200, first.content)
        data = self.assert_record(first.json(), row)
        self.assertEqual(
            (data["status"], data["cancel_source"], data["can_cancel"]),
            ("cancel_requested", "care", False),
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "cancel_requested")
        self.assertEqual(self.vendor_post.call_count, 1)
        row.refresh_from_db()
        self.assertEqual(row.cancelled_by, self.superuser)

    def test_a_cancel_that_loses_the_race_shows_the_payment(self):
        row = self.pushed()
        self.vendor_answers(
            {**LIVE_CANCEL_ACCEPTED, "p2pRequestId": row.p2p_request_id},
            doc_authorized_body(
                row.reference, row.p2p_request_id, amount=100.0, amountOriginal=100.0
            ),
        )

        cancelled = self.cancel(row)
        self.assertEqual(cancelled.json()["status"], "cancel_requested")
        data = self.refresh(row).json()

        self.assertEqual(data["status"], "paid")
        self.assertEqual(data["txn"]["txn_id"], FAKE_TXN_ID)
        self.assertEqual(data["cancel_source"], "care")
        self.assertIsNotNone(data["reconciliation_id"])

    def test_cancel_while_the_payment_is_being_updated_is_423(self):
        row = self.pushed()

        with patch.object(pos, "lock_row", side_effect=ObjectLocked):
            response = self.cancel(row)

        self.assertEqual(response.status_code, 423)
        self.assertEqual(
            response.json(),
            {"detail": "The resource you are trying to access is locked"},
        )
        self.assertEqual(self.vendor_post.call_count, 0)
        row.refresh_from_db()
        self.assertEqual((row.status, row.cancel_source), (Status.PUSHED, ""))

    def test_a_payment_reported_paid_offers_no_cancel(self):
        row = self.pushed(
            error_code=pos.SETTLEMENT_FAILED,
            txn_id=FAKE_TXN_ID,
            vendor_data={"txn_id": FAKE_TXN_ID, "abstract_status": "AUTHORIZED"},
        )

        data = self.cancel(row).json()

        self.assertEqual(
            (data["status"], data["can_cancel"], data["cancel_source"]),
            ("pushed", False, None),
        )
        self.assertEqual(data["txn"]["txn_id"], FAKE_TXN_ID)
        self.assertEqual(self.vendor_post.call_count, 0)

    def test_cancel_while_the_push_is_in_flight_is_409(self):
        row = self.make_pos_payment(self.invoice, self.terminal)

        response = self.cancel(row)

        body = self.assert_refusal(response, 409, pos.PUSH_IN_PROGRESS)
        payment = self.assert_record(body["payment"], row)
        self.assertEqual(payment["status"], "initiating")
        row.refresh_from_db()
        self.assertEqual(row.status, Status.INITIATING)


# --- what core shows of a POS payment ---------------------------------------


class TestCoreReconciliation(PosApiTestBase):
    def reconciliation_url(self, reconciliation=None):
        url = f"/api/v1/facility/{self.facility.external_id}/payment_reconciliation/"
        return f"{url}{reconciliation.external_id}/" if reconciliation else url

    def collected(self) -> PaymentReconciliation:
        self.accept_push()
        created = self.create_payment().json()
        row = RazorpayPOSPayment.objects.get(external_id=created["id"])
        self.vendor_answers(
            doc_authorized_body(
                row.reference, row.p2p_request_id, amount=100.0, amountOriginal=100.0
            )
        )
        self.assertEqual(self.refresh(row).json()["status"], "paid")
        row.refresh_from_db()
        return row.reconciliation

    def test_core_shows_the_pos_details(self):
        reconciliation = self.collected()

        response = self.client.get(self.reconciliation_url(reconciliation))

        self.assertEqual(response.status_code, 200, response.content)
        details = response.json()["extensions"]["care_razorpay__pos"]
        row = RazorpayPOSPayment.objects.get(reconciliation=reconciliation)
        self.assertEqual(details["pos_payment_id"], str(row.external_id))
        self.assertEqual(details["txn_id"], FAKE_TXN_ID)
        self.assertEqual(details["terminal_name"], self.terminal.name)
        self.assertEqual(response.json()["kind"], "deposit")
        self.assertEqual(response.json()["reference_number"], FAKE_TXN_ID)

    def test_a_core_create_cannot_write_the_pos_details(self):
        response = self.client.post(
            self.reconciliation_url(),
            {
                "target_invoice": str(self.invoice.external_id),
                "account": str(self.account.external_id),
                "reconciliation_type": "payment",
                "status": "active",
                "kind": "deposit",
                "issuer_type": "patient",
                "outcome": "complete",
                "method": "cash",
                "reference_number": "cash-forged",
                "tendered_amount": "10",
                "returned_amount": "0",
                "extensions": {"care_razorpay__pos": {"txn_id": "forged"}},
            },
            format="json",
        )

        self.assertLess(response.status_code, 300, response.content)
        stored = PaymentReconciliation.objects.get(reference_number="cash-forged")
        self.assertNotIn("care_razorpay__pos", stored.extensions)

    def test_a_core_update_keeps_the_pos_details(self):
        reconciliation = self.collected()
        details = reconciliation.extensions["care_razorpay__pos"]

        response = self.client.put(
            self.reconciliation_url(reconciliation),
            {
                "reconciliation_type": "payment",
                "status": "active",
                "kind": "deposit",
                "issuer_type": "patient",
                "outcome": "complete",
                "method": reconciliation.method,
                "reference_number": reconciliation.reference_number,
                "note": "Checked against the charge slip.",
                "extensions": {"care_razorpay__pos": {"txn_id": "forged"}},
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.content)
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.note, "Checked against the charge slip.")
        self.assertEqual(reconciliation.extensions["care_razorpay__pos"], details)
