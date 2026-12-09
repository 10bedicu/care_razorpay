import uuid

import django.core.validators
import django.db.models.deletion
import django.db.models.functions.text
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    # pinned to the migrations that create the referenced models, not the
    # current core heads, so the plug migrates on older CARE releases too
    dependencies = [
        ("care_razorpay", "0007_qr_review_and_captured_payments"),
        ("emr", "0080_alter_activitydefinition_category_and_more"),
        ("facility", "0478_facility_discount_codes_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="RazorpayPOSConfig",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "external_id",
                    models.UUIDField(db_index=True, default=uuid.uuid4, unique=True),
                ),
                (
                    "created_date",
                    models.DateTimeField(auto_now_add=True, db_index=True, null=True),
                ),
                (
                    "modified_date",
                    models.DateTimeField(auto_now=True, db_index=True, null=True),
                ),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("username", models.CharField(max_length=64)),
                ("api_key", models.CharField(max_length=255)),
                ("org_code", models.CharField(blank=True, default="", max_length=25)),
                (
                    "facility",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="razorpay_pos_config",
                        to="facility.facility",
                    ),
                ),
                (
                    "updated_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.CreateModel(
            name="RazorpayPOSTerminal",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "external_id",
                    models.UUIDField(db_index=True, default=uuid.uuid4, unique=True),
                ),
                (
                    "created_date",
                    models.DateTimeField(auto_now_add=True, db_index=True, null=True),
                ),
                (
                    "modified_date",
                    models.DateTimeField(auto_now=True, db_index=True, null=True),
                ),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("name", models.CharField(max_length=100)),
                (
                    "serial_number",
                    models.CharField(
                        max_length=64,
                        validators=[
                            django.core.validators.RegexValidator(
                                "^[A-Za-z0-9_-]{1,64}$"
                            )
                        ],
                    ),
                ),
                (
                    "terminal_type",
                    models.CharField(
                        choices=[("android", "Android"), ("soundbox", "Soundbox")],
                        max_length=16,
                    ),
                ),
                (
                    "account_label",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("is_active", models.BooleanField(db_index=True, default=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "facility",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="facility.facility",
                    ),
                ),
                (
                    "location",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="emr.facilitylocation",
                    ),
                ),
                (
                    "updated_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="RazorpayPOSPayment",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "external_id",
                    models.UUIDField(db_index=True, default=uuid.uuid4, unique=True),
                ),
                (
                    "created_date",
                    models.DateTimeField(auto_now_add=True, db_index=True, null=True),
                ),
                (
                    "modified_date",
                    models.DateTimeField(auto_now=True, db_index=True, null=True),
                ),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("amount", models.DecimalField(decimal_places=2, max_digits=14)),
                ("mode", models.CharField(max_length=16)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("initiating", "Initiating"),
                            ("pushed", "Pushed"),
                            ("cancel_requested", "Cancel Requested"),
                            ("unknown", "Unknown"),
                            ("paid", "Paid"),
                            ("failed", "Failed"),
                            ("cancelled", "Cancelled"),
                            ("expired", "Expired"),
                        ],
                        db_index=True,
                        default="initiating",
                        max_length=20,
                    ),
                ),
                (
                    "p2p_request_id",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                (
                    "vendor_message_code",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("error_code", models.CharField(blank=True, default="", max_length=48)),
                (
                    "vendor_error_code",
                    models.CharField(blank=True, default="", max_length=48),
                ),
                (
                    "error_message",
                    models.CharField(blank=True, default="", max_length=256),
                ),
                ("pushed_at", models.DateTimeField(blank=True, null=True)),
                ("last_status_at", models.DateTimeField(blank=True, null=True)),
                ("last_polled_at", models.DateTimeField(blank=True, null=True)),
                ("cancel_requested_at", models.DateTimeField(blank=True, null=True)),
                ("closed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "cancel_source",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("care", "Care"),
                            ("timeout", "Timeout"),
                            ("terminal", "Terminal"),
                        ],
                        default="",
                        max_length=8,
                    ),
                ),
                (
                    "watch_until",
                    models.DateTimeField(blank=True, db_index=True, null=True),
                ),
                ("txn_id", models.CharField(blank=True, default="", max_length=64)),
                (
                    "paid_amount",
                    models.DecimalField(
                        blank=True, decimal_places=2, max_digits=14, null=True
                    ),
                ),
                ("method", models.CharField(blank=True, default="", max_length=8)),
                ("vendor_data", models.JSONField(blank=True, default=dict)),
                ("settle_failures", models.PositiveSmallIntegerField(default=0)),
                ("needs_review", models.BooleanField(db_index=True, default=False)),
                ("review_reason", models.TextField(blank=True, default="")),
                (
                    "cancelled_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "invoice",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="emr.invoice",
                    ),
                ),
                (
                    "reconciliation",
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="razorpay_pos_payment",
                        to="emr.paymentreconciliation",
                    ),
                ),
                (
                    "terminal",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="payments",
                        to="care_razorpay.razorpayposterminal",
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="razorpayposterminal",
            constraint=models.UniqueConstraint(
                django.db.models.functions.text.Lower("serial_number"),
                models.F("terminal_type"),
                condition=models.Q(("deleted", False)),
                name="razorpay_pos_terminal_unique_serial",
            ),
        ),
        migrations.AddIndex(
            model_name="razorpaypospayment",
            index=models.Index(
                fields=["status", "last_polled_at"], name="razorpay_pos_status_polled"
            ),
        ),
        migrations.AddIndex(
            model_name="razorpaypospayment",
            index=models.Index(
                fields=["invoice", "-created_date"], name="razorpay_pos_invoice_recent"
            ),
        ),
        migrations.AddConstraint(
            model_name="razorpaypospayment",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("deleted", False),
                    (
                        "status__in",
                        ("initiating", "pushed", "cancel_requested", "unknown"),
                    ),
                ),
                fields=("terminal",),
                name="razorpay_pos_one_active_per_terminal",
            ),
        ),
        migrations.AddConstraint(
            model_name="razorpaypospayment",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("deleted", False),
                    (
                        "status__in",
                        ("initiating", "pushed", "cancel_requested", "unknown"),
                    ),
                ),
                fields=("invoice",),
                name="razorpay_pos_one_active_per_invoice",
            ),
        ),
        migrations.AddConstraint(
            model_name="razorpaypospayment",
            constraint=models.UniqueConstraint(
                condition=models.Q(("p2p_request_id", ""), _negated=True),
                fields=("p2p_request_id",),
                name="razorpay_pos_unique_request",
            ),
        ),
        migrations.AddConstraint(
            model_name="razorpaypospayment",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("status", "paid"), models.Q(("txn_id", ""), _negated=True)
                ),
                fields=("txn_id",),
                name="razorpay_pos_unique_paid_txn",
            ),
        ),
        migrations.AddConstraint(
            model_name="razorpaypospayment",
            constraint=models.CheckConstraint(
                condition=models.Q(("amount__gt", 0)),
                name="razorpay_pos_amount_positive",
            ),
        ),
        migrations.AddConstraint(
            model_name="razorpaypospayment",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("status", "paid"), _negated=True),
                    ("reconciliation__isnull", False),
                    _connector="OR",
                ),
                name="razorpay_pos_paid_has_reconciliation",
            ),
        ),
    ]
