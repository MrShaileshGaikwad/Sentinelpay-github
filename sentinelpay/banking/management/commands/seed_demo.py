"""Create synthetic demo customers. The password comes from DEMO_PASSWORD and is never hard-coded."""
import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from banking.models import BankAccount, Beneficiary, Customer, Transaction
from banking.services import INITIAL_ACCOUNT_CREDIT, credit_account

DEMO_CUSTOMERS = [
    ("demo.customer1", "Asha", "Demo", 1),
    ("demo.customer2", "Ravi", "Demo", 2),
]


class Command(BaseCommand):
    help = "Create synthetic demo customers, accounts and beneficiaries."

    def handle(self, *args, **options):
        password = os.environ.get("DEMO_PASSWORD", "")
        if len(password) < 12:
            raise CommandError("Set DEMO_PASSWORD to at least 12 characters in the environment.")
        User = get_user_model()
        Beneficiary.objects.get_or_create(
            owner=None,
            destination_ref="SYN-DEST-000000",
            defaults={"name": "Sample Utility Co"},
        )
        for username, first, last, n in DEMO_CUSTOMERS:
            with transaction.atomic():
                user, created = User.objects.get_or_create(
                    username=username, defaults={"first_name": first, "last_name": last}
                )
                if created:
                    user.set_password(password)
                    user.save()
                Customer.objects.get_or_create(
                    user=user,
                    defaults={
                        "first_name": first,
                        "last_name": last,
                        "email": user.email,
                    },
                )
                account, account_created = BankAccount.objects.get_or_create(
                    account_ref=f"SYN-{n:08d}",
                    defaults={
                        "owner": user,
                        "account_type": BankAccount.AccountType.SAVINGS,
                        "account_status": BankAccount.AccountStatus.ACTIVE,
                    },
                )
                if account_created:
                    credit_account(
                        account_id=account.pk,
                        amount=INITIAL_ACCOUNT_CREDIT,
                        transaction_type=Transaction.Type.SYSTEM_CREDIT,
                        description="Initial Account Credit",
                    )
        self.stdout.write("Demo customers are ready.")
