from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("warehouse", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="purchaseorder",
            name="creation_key",
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="purchaseorder",
            name="supplier_sent_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="Отправлен поставщику"),
        ),
        migrations.AddField(
            model_name="transfer",
            name="creation_key",
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
    ]
