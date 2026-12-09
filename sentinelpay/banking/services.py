from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from audit.services import record_event

from .models import BankAccount, Transaction

INITIAL_ACCOUNT_CREDIT = Decimal("500000.00")
MAX_ACCOUNT_BALANCE = Decimal("9999999999999999.99")


class AccountCreditError(ValueError):
    pass


@transaction.atomic
def credit_account(*, account_id, amount, transaction_type, description, actor=None):
    try:
        amount = Decimal(str(amount))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise AccountCreditError("Enter a valid credit amount.") from exc

    if not amount.is_finite() or amount <= 0:
        raise AccountCreditError("Credit amount must be greater than zero.")
    try:
        rounded_amount = amount.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise AccountCreditError("Credit amount exceeds the supported precision.") from exc
    if amount != rounded_amount:
        raise AccountCreditError("Credit amount must use at most two decimal places.")
    amount = rounded_amount
    if transaction_type not in (
        Transaction.Type.ADMIN_CREDIT,
        Transaction.Type.SYSTEM_CREDIT,
    ):
        raise AccountCreditError("Invalid account credit type.")
    if transaction_type == Transaction.Type.ADMIN_CREDIT and not (
        actor and actor.is_superuser
    ):
        raise AccountCreditError("Only a superuser can create an administrative credit.")
    if not description or len(description) > 150:
        raise AccountCreditError("A valid credit description is required.")

    account = BankAccount.objects.select_for_update().get(pk=account_id)
    if account.account_status != BankAccount.AccountStatus.ACTIVE:
        raise AccountCreditError("Credits can only be applied to active accounts.")

    new_balance = account.balance + amount
    new_ledger_balance = account.ledger_balance + amount
    if new_balance > MAX_ACCOUNT_BALANCE or new_ledger_balance > MAX_ACCOUNT_BALANCE:
        raise AccountCreditError("Credit would exceed the account balance limit.")

    BankAccount.objects.filter(pk=account.pk).update(
        balance=F("balance") + amount,
        ledger_balance=F("ledger_balance") + amount,
    )
    now = timezone.now()
    credit = Transaction.objects.create(
        account=account,
        transaction_type=transaction_type,
        description=description,
        amount=amount,
        currency=account.currency,
        transaction_status=Transaction.Status.SUCCEEDED,
        channel=(
            "ADMIN"
            if transaction_type == Transaction.Type.ADMIN_CREDIT
            else "SYSTEM"
        ),
        created_at=now,
        processed_at=now,
    )
    record_event(
        actor=actor,
        action=(
            "ADMIN_ACCOUNT_CREDITED"
            if transaction_type == Transaction.Type.ADMIN_CREDIT
            else "SYSTEM_ACCOUNT_CREDITED"
        ),
        object_type="Transaction",
        object_id=credit.pk,
        metadata={
            "account_id": account.pk,
            "customer_id": account.owner_id,
            "amount": str(amount),
            "currency": account.currency,
            "transaction_type": transaction_type,
            "balance_after": str(new_balance),
            "ledger_balance_after": str(new_ledger_balance),
        },
    )
    return credit
