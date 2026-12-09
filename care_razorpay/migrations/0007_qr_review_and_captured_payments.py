import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("care_razorpay", "0006_razorpayqrcode"),
        ("emr", "0080_alter_activitydefinition_category_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="razorpayqrcode",
            name="needs_review",
            field=models.BooleanField(db_default=False, db_index=True, default=False),
        ),
        migrations.AddField(
            model_name="razorpayqrcode",
            name="review_reason",
            field=models.TextField(blank=True, db_default="", default=""),
        ),
        migrations.CreateModel(
            name="RazorpayCapturedPayment",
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
                ("reference", models.CharField(max_length=255)),
                (
                    "channel",
                    models.CharField(
                        choices=[
                            ("payment_link", "Payment Link"),
                            ("qr_code", "Qr Code"),
                            ("pos", "Pos"),
                        ],
                        max_length=16,
                    ),
                ),
                ("amount", models.DecimalField(decimal_places=2, max_digits=14)),
                (
                    "transfer_status",
                    models.CharField(
                        choices=[
                            ("not_required", "Not Required"),
                            ("pending", "Pending"),
                            ("created", "Created"),
                            ("failed", "Failed"),
                            ("skipped", "Skipped"),
                        ],
                        db_index=True,
                        default="not_required",
                        max_length=16,
                    ),
                ),
                (
                    "transfer_id",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("transfer_error", models.TextField(blank=True, default="")),
                ("transfer_attempts", models.PositiveSmallIntegerField(default=0)),
                ("needs_review", models.BooleanField(db_index=True, default=False)),
                ("review_reason", models.TextField(blank=True, default="")),
                (
                    "invoice",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="emr.invoice"
                    ),
                ),
                (
                    "payment",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="captured_payments",
                        to="care_razorpay.razorpaypayment",
                    ),
                ),
                (
                    "qr_code",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="captured_payments",
                        to="care_razorpay.razorpayqrcode",
                    ),
                ),
                (
                    "reconciliation",
                    models.OneToOneField(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="emr.paymentreconciliation",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("deleted", False)),
                        fields=("invoice", "reference"),
                        name="razorpay_captured_unique_reference",
                    )
                ],
            },
        ),
    ]
