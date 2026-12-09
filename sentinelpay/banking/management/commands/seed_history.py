from datetime import timedelta
from decimal import Decimal
import random

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from banking.models import BankAccount, Customer, Transaction


class Command(BaseCommand):
    help = "Create synthetic transaction history for the local superuser and Shailesh17."

    def add_arguments(self, parser):
        parser.add_argument("--count", type=int, default=20)
        parser.add_argument("--days", type=int, default=70)

    def handle(self, *args, **options):
        count = max(1, options["count"])
        days = max(1, options["days"])
        now = timezone.now()
        random.seed(2026)
        User = get_user_model()

        superusers = list(User.objects.filter(is_superuser=True).order_by("id"))
        shailesh = list(User.objects.filter(username__iexact="Shailesh17"))
        targets = []

        if superusers:
            targets.append(superusers[0])
        targets.extend(user for user in shailesh if user not in targets)

        if not targets:
            raise RuntimeError("No matching superuser or Shailesh17 user found.")

        descriptions = [
            ("TRANSFER", "UPI transfer to Arjun Stores"),
            ("PAYMENT", "Electricity bill payment"),
            ("WITHDRAWAL", "ATM cash withdrawal"),
            ("PAYMENT", "Mobile recharge"),
            ("TRANSFER", "Rent transfer"),
            ("DEPOSIT", "Salary credit"),
            ("PAYMENT", "Fuel purchase"),
            ("TRANSFER", "UPI transfer to Priya Traders"),
            ("PAYMENT", "Internet bill payment"),
            ("DEPOSIT", "Refund received"),
            ("PAYMENT", "Grocery purchase"),
            ("TRANSFER", "Friend repayment"),
            ("WITHDRAWAL", "Branch cash withdrawal"),
            ("PAYMENT", "DTH recharge"),
            ("TRANSFER", "Insurance premium transfer"),
            ("PAYMENT", "Dining payment"),
            ("DEPOSIT", "Interest credit"),
            ("PAYMENT", "Medical payment"),
            ("TRANSFER", "Subscription payment"),
            ("PAYMENT", "Online shopping payment"),
        ]

        amounts = [
            1250, 2890, 3500, 799, 18500, 62400, 4200, 2100,
            1599, 3200, 4680, 2750, 5000, 999, 7800, 3485,
            1120, 6200, 1299, 8950,
        ]

        created_total = 0

        for user_index, user in enumerate(targets):
            Customer.objects.get_or_create(
                user=user,
                defaults={
                    "first_name": user.first_name or ("Shailesh" if user.username.lower() == "shailesh17" else "Demo"),
                    "last_name": user.last_name or ("Gaikwad" if user.username.lower() == "shailesh17" else "Superuser"),
                },
            )
            account = BankAccount.objects.filter(owner=user).order_by("id").first()
            if not account:
                account = BankAccount.objects.create(
                    owner=user,
                    account_ref=f"SYN-HISTORY-{user.id:08d}",
                    account_type=BankAccount.AccountType.SAVINGS,
                    currency="INR",
                    balance=Decimal("250000.00"),
                    ledger_balance=Decimal("250000.00"),
                    account_status=BankAccount.AccountStatus.ACTIVE,
                    opened_at=now - timedelta(days=days),
                )

            with transaction.atomic():
                Transaction.objects.filter(
                    account=account,
                    description__startswith="Demo history:",
                ).delete()

                for index in range(count):
                    transaction_index = (index + user_index * 3) % len(descriptions)
                    type_name, description_text = descriptions[transaction_index]
                    day_offset = int(index * days / max(count - 1, 1))
                    created_at = now - timedelta(
                        days=days - day_offset,
                        minutes=random.randint(0, 59),
                    )

                    if index in (3, 11, 17):
                        status = Transaction.Status.FAILED
                        risk_score = Decimal(str(random.randint(70, 94)))
                    elif index in (7, 14):
                        status = Transaction.Status.HELD_FOR_REVIEW
                        risk_score = Decimal(str(random.randint(55, 79)))
                    elif index in (5, 9):
                        status = Transaction.Status.PENDING
                        risk_score = Decimal(str(random.randint(25, 54)))
                    else:
                        status = Transaction.Status.SUCCEEDED
                        risk_score = Decimal(str(random.randint(8, 49)))

                    amount = Decimal(str(amounts[transaction_index]))
                    Transaction.objects.create(
                        account=account,
                        transaction_type=getattr(Transaction.Type, type_name),
                        description=f"Demo history: {description_text}",
                        amount=amount,
                        currency="INR",
                        transaction_status=status,
                        channel=random.choice(["WEB", "UPI", "CARD", "MOBILE"]),
                        ip_address=random.choice(["103.21.58.10", "49.36.120.44", "172.16.24.18"]),
                        device_id=f"demo-device-{user_index + 1}",
                        risk_score=risk_score,
                        created_at=created_at,
                        processed_at=created_at + timedelta(seconds=random.randint(1, 900)),
                        processing_time_ms=random.randint(120, 2400),
                    )
                    created_total += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Created {created_total} demo transactions across {len(targets)} users."
            )
        )
