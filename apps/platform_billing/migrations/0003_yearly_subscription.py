"""The platform subscription is paid once a year instead of every quarter.

yearly_fee_etb is the old quarterly fee x 4, paid_quarters_count becomes paid_years_count (rounded up) and
"quarterly" payments become "yearly". Each trainer keeps the paid_until date they already have.
"""

from django.db import migrations, models
from django.db.models import F


def quarterly_to_yearly(apps, schema_editor):
    Plan = apps.get_model("platform_billing", "PricingPlan")
    Billing = apps.get_model("platform_billing", "TrainerBilling")
    Payment = apps.get_model("platform_billing", "PlatformPayment")
    Plan.objects.update(yearly_fee_etb=F("yearly_fee_etb") * 4)
    Billing.objects.update(yearly_fee_etb=F("yearly_fee_etb") * 4)
    for row in Billing.objects.filter(paid_years_count__gt=0).only("id", "paid_years_count"):
        Billing.objects.filter(pk=row.pk).update(paid_years_count=max(1, -(-row.paid_years_count // 4)))
    Payment.objects.filter(kind="quarterly").update(kind="yearly")


def yearly_to_quarterly(apps, schema_editor):
    Plan = apps.get_model("platform_billing", "PricingPlan")
    Billing = apps.get_model("platform_billing", "TrainerBilling")
    Payment = apps.get_model("platform_billing", "PlatformPayment")
    Plan.objects.update(yearly_fee_etb=F("yearly_fee_etb") / 4)
    Billing.objects.update(yearly_fee_etb=F("yearly_fee_etb") / 4)
    Payment.objects.filter(kind="yearly").update(kind="quarterly")


class Migration(migrations.Migration):

    dependencies = [
        ("platform_billing", "0002_seed_plan"),
    ]

    operations = [
        migrations.RenameField(model_name="pricingplan", old_name="quarterly_fee_etb", new_name="yearly_fee_etb"),
        migrations.RenameField(model_name="trainerbilling", old_name="quarterly_fee_etb", new_name="yearly_fee_etb"),
        migrations.RenameField(model_name="trainerbilling", old_name="paid_quarters_count", new_name="paid_years_count"),
        migrations.AlterField(
            model_name="platformpayment",
            name="kind",
            field=models.CharField(choices=[("setup", "Setup fee"), ("yearly", "Yearly fee")], max_length=16),
        ),
        migrations.RunPython(quarterly_to_yearly, yearly_to_quarterly),
        migrations.AlterField(
            model_name="pricingplan",
            name="yearly_fee_etb",
            field=models.DecimalField(decimal_places=2, default=20000, max_digits=12),
        ),
        migrations.AlterField(
            model_name="trainerbilling",
            name="yearly_fee_etb",
            field=models.DecimalField(decimal_places=2, default=20000, max_digits=12),
        ),
    ]
