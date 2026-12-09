from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from audit.models import AuditEvent
from banking.models import BankAccount, Transaction


@pytest.mark.django_db
def test_superuser_credit_updates_balances_and_records_transaction_and_audit(
    client, customer, account
):
    admin_user = get_user_model().objects.create_superuser(
        username="credit-admin",
        email="admin@example.test",
        password="Secure-Admin-Password-2026!",
    )
    client.force_login(admin_user)
    url = reverse("admin:banking_bankaccount_direct_credit")

    page = client.get(url)
    assert page.status_code == 200
    assert b"Credit amount" in page.content

    response = client.post(url, {"account": account.pk, "amount": "10000.00"})

    assert response.status_code == 302
    account.refresh_from_db()
    assert account.balance == Decimal("260000.00")
    assert account.ledger_balance == Decimal("260000.00")
    credit = Transaction.objects.get(
        transaction_type=Transaction.Type.ADMIN_CREDIT
    )
    assert credit.account == account
    assert credit.account.owner == customer
    assert credit.amount == Decimal("10000.00")
    assert credit.currency == "INR"
    assert credit.transaction_status == Transaction.Status.SUCCEEDED
    assert credit.get_transaction_type_display() == "ADMIN CREDIT"
    event = AuditEvent.objects.get(
        action="ADMIN_ACCOUNT_CREDITED",
        object_type="Transaction",
        object_id=str(credit.pk),
    )
    assert event.actor == admin_user
    assert event.metadata["customer_id"] == customer.pk
    assert event.metadata["amount"] == "10000.00"

    client.force_login(customer)
    history = client.get(reverse("transaction-history"))
    assert history.status_code == 200
    assert b"ADMIN CREDIT" in history.content
    assert b"Superuser credit" in history.content

    client.force_login(admin_user)
    detail = client.get(
        reverse(
            "payments:fraud-transaction",
            kwargs={"transaction_id": credit.pk},
        )
    )
    assert detail.status_code == 200
    assert b"ADMIN CREDIT" in detail.content
    assert b"Not assessed" in detail.content


@pytest.mark.django_db
def test_native_superuser_credit_page_credits_account_and_records_audit(
    client, customer, account
):
    admin_user = get_user_model().objects.create_superuser(
        username="native-credit-admin",
        email="native-admin@example.test",
        password="Secure-Admin-Password-2026!",
    )
    client.force_login(admin_user)
    url = reverse("customer-account-credit")

    page = client.get(url)
    assert page.status_code == 200
    assert b"Superuser operations" in page.content
    assert b"Simulated operation" not in page.content
    assert b"Enter a positive amount. The account balance" not in page.content
    assert b"No real money is moved" not in page.content
    dashboard = client.get(reverse("dashboard"))
    assert b"Credit customer account" not in dashboard.content
    assert b">Administration<" in dashboard.content

    response = client.post(url, {"account": account.pk, "amount": "1250.00"})

    assert response.status_code == 302
    assert response["Location"] == url
    account.refresh_from_db()
    assert account.balance == Decimal("251250.00")
    assert account.ledger_balance == Decimal("251250.00")
    credit = Transaction.objects.get(
        transaction_type=Transaction.Type.ADMIN_CREDIT
    )
    assert credit.account == account
    assert credit.amount == Decimal("1250.00")
    assert AuditEvent.objects.filter(
        action="ADMIN_ACCOUNT_CREDITED",
        object_type="Transaction",
        object_id=str(credit.pk),
        actor=admin_user,
    ).exists()


@pytest.mark.django_db
def test_native_account_credit_page_is_for_superusers_only(client, customer, account):
    client.force_login(customer)

    response = client.get(reverse("customer-account-credit"))

    assert response.status_code == 403
    dashboard = client.get(reverse("dashboard"))
    assert b"Credit customer account" not in dashboard.content
    assert b"Django administration" not in dashboard.content
    assert not Transaction.objects.filter(
        transaction_type=Transaction.Type.ADMIN_CREDIT
    ).exists()


@pytest.mark.django_db
def test_customer_cannot_access_or_submit_admin_credit(client, customer, account):
    client.force_login(customer)
    url = reverse("admin:banking_bankaccount_direct_credit")

    response = client.get(url)

    assert response.status_code == 302
    assert "admin/login" in response["Location"]
    client.post(url, {"account": account.pk, "amount": "10000.00"})
    account.refresh_from_db()
    assert account.balance == Decimal("250000.00")
    assert account.ledger_balance == Decimal("250000.00")
    assert not Transaction.objects.filter(
        transaction_type=Transaction.Type.ADMIN_CREDIT
    ).exists()


@pytest.mark.django_db
def test_staff_without_superuser_status_cannot_credit_accounts(
    client, customer, account
):
    staff_user = get_user_model().objects.create_user(
        username="credit-staff",
        password="Secure-Staff-Password-2026!",
        is_staff=True,
    )
    client.force_login(staff_user)

    response = client.get(reverse("admin:banking_bankaccount_direct_credit"))

    assert response.status_code == 403
    account.refresh_from_db()
    assert account.balance == Decimal("250000.00")
    assert not Transaction.objects.filter(
        transaction_type=Transaction.Type.ADMIN_CREDIT
    ).exists()


@pytest.mark.django_db
def test_admin_credit_rejects_nonpositive_amount(client, account):
    admin_user = get_user_model().objects.create_superuser(
        username="credit-validator",
        email="validator@example.test",
        password="Secure-Validator-Password-2026!",
    )
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:banking_bankaccount_direct_credit"),
        {"account": account.pk, "amount": "0.00"},
    )

    assert response.status_code == 200
    assert response.context["form"].has_error("amount")
    account.refresh_from_db()
    assert account.balance == Decimal("250000.00")
    assert account.ledger_balance == Decimal("250000.00")
    assert not Transaction.objects.filter(
        transaction_type=Transaction.Type.ADMIN_CREDIT
    ).exists()
