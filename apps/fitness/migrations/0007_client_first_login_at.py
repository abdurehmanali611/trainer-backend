from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('fitness', '0006_alter_client_otp'),
    ]

    operations = [
        migrations.AddField(
            model_name='client',
            name='first_login_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
