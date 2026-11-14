from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("fitness", "0009_alter_payment_channel"),
    ]

    operations = [
        # Feature 21: remark-online outcomes (Approved / Rescheduling).
        migrations.AlterField(
            model_name="session",
            name="status",
            field=models.CharField(
                choices=[
                    ("scheduled", "Scheduled"),
                    ("completed", "Completed"),
                    ("canceled", "Canceled"),
                    ("no_show", "No-show"),
                    ("approved", "Approved"),
                    ("rescheduling", "Rescheduling"),
                ],
                default="scheduled",
                max_length=16,
            ),
        ),
        # Feature 29: diary entries record what was actually used OR what the
        # client intends to use.
        migrations.AddField(
            model_name="fooddiaryentry",
            name="intent",
            field=models.CharField(
                choices=[("actual", "Actually used"), ("intended", "Intends to use")],
                default="actual",
                max_length=12,
            ),
        ),
        # Feature 26: client diet self-reports (trainer read-only).
        migrations.CreateModel(
            name="DietAdherence",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "diet_plan",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=models.CASCADE,
                        related_name="adherence_reports",
                        to="fitness.dietplan",
                    ),
                ),
                (
                    "session",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=models.SET_NULL,
                        related_name="adherence_reports",
                        to="fitness.session",
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[("approved", "Approved"), ("declined", "Declined")],
                        max_length=12,
                    ),
                ),
                ("reason", models.TextField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "client",
                    models.ForeignKey(
                        on_delete=models.CASCADE,
                        related_name="diet_adherence",
                        to="fitness.client",
                    ),
                ),
            ],
            options={
                "verbose_name_plural": "Diet adherence reports",
                "ordering": ["-created_at"],
            },
        ),
        # Feature 26/31: notification types grow (billing warnings, diet
        # reports) and the column widens to 24.
        migrations.AlterField(
            model_name="notification",
            name="type",
            field=models.CharField(
                choices=[
                    ("booking", "Booking"),
                    ("payment", "Payment"),
                    ("message", "Message"),
                    ("alert", "Alert"),
                    ("achievement", "Achievement"),
                    ("request", "Request"),
                    ("billing_warning", "Billing warning"),
                    ("billing_expired", "Billing expired"),
                    ("billing_on_hold", "Billing on hold"),
                    ("diet", "Diet report"),
                ],
                default="alert",
                max_length=24,
            ),
        ),
    ]
