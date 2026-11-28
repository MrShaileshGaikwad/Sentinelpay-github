from django.db import migrations, models


def clear_generated_card_expiry_dates(apps, schema_editor):
    BankAccount = apps.get_model("banking", "BankAccount")
    BankAccount.objects.using(schema_editor.connection.alias).update(
        debit_card_expiry_date=None
    )


class Migration(migrations.Migration):

    dependencies = [
        ("banking", "0007_bankaccount_debit_card_expiry_date"),
    ]

    operations = [
        migrations.AlterField(
            model_name="bankaccount",
            name="debit_card_expiry_date",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.RunPython(
            clear_generated_card_expiry_dates,
            migrations.RunPython.noop,
        ),
    ]
