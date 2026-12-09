from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from banking.models import BankAccount, Transaction
from payments.services import create_payment


def create_transaction(account, *, when, transaction_type="TRANSFER", status="SUCCEEDED",
                       description="Utility payment", beneficiary=None):
    return Transaction.objects.create(
        account=account,
        beneficiary=beneficiary,
        transaction_type=transaction_type,
        description=description,
        amount=Decimal("125.50"),
        currency="INR",
        transaction_status=status,
        created_at=when,
    )


def local_datetime(day, at):
    return timezone.make_aware(datetime.combine(day, at))


@pytest.mark.django_db
def test_dashboard_card_uses_owned_account_balances_and_masks_account(client, customer, account, other_customer):
    customer.first_name = "Alice"
    customer.last_name = "Demo"
    customer.save(update_fields=["first_name", "last_name"])
    account.balance = Decimal("249000.00")
    account.ledger_balance = Decimal("250000.00")
    account.save(update_fields=["balance", "ledger_balance"])
    BankAccount.objects.create(
        owner=other_customer,
        account_ref="OTHER-ACCOUNT-9999",
        balance=Decimal("999999.00"),
    )
    client.force_login(customer)

    response = client.get(reverse("dashboard"))

    assert response.status_code == 200
    assert b"Alice Demo" in response.content
    assert b"\xe2\x82\xb9" in response.content
    assert b"2,49,000.00" in response.content
    assert b"2,50,000.00" in response.content
    assert b"**** 0001" in response.content
    assert b"data-account-toggle" in response.content
    assert b"data-account-copy" in response.content
    assert b"OTHER-ACCOUNT-9999" not in response.content
    assert b"999999.00" not in response.content
    assert b"Card valid thru" not in response.content


@pytest.mark.django_db
def test_history_filters_combine_and_include_both_custom_date_boundaries(
    client, customer, account, old_beneficiary
):
    today = timezone.localdate()
    start = today - timedelta(days=3)
    end = today - timedelta(days=2)
    first = create_transaction(
        account,
        beneficiary=old_beneficiary,
        when=local_datetime(start, time.min),
    )
    last = create_transaction(
        account,
        beneficiary=old_beneficiary,
        when=local_datetime(end, time.max),
    )
    create_transaction(
        account,
        beneficiary=old_beneficiary,
        when=local_datetime(start - timedelta(days=1), time.max),
    )
    create_transaction(
        account,
        beneficiary=old_beneficiary,
        when=local_datetime(start, time.max),
        transaction_type=Transaction.Type.PAYMENT,
    )
    client.force_login(customer)

    response = client.get(
        reverse("transaction-history"),
        {
            "transaction_type": Transaction.Type.TRANSFER,
            "date_range": "custom",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "status": Transaction.Status.SUCCEEDED,
            "search": "Utility",
        },
    )

    assert response.status_code == 200
    assert response.context["page_obj"].paginator.count == 2
    visible_references = {item.transaction_reference for item in response.context["page_obj"]}
    assert visible_references == {first.transaction_reference, last.transaction_reference}


@pytest.mark.django_db
def test_history_search_matches_reference_and_never_returns_another_users_transaction(
    client, customer, account, other_customer
):
    own = create_transaction(
        account,
        when=timezone.now(),
        description="Reference search fixture",
    )
    other_account = BankAccount.objects.create(
        owner=other_customer,
        account_ref="OTHER-ACCOUNT-1234",
        balance=Decimal("500.00"),
    )
    other = create_transaction(
        other_account,
        when=timezone.now(),
        description="Reference search fixture",
    )
    client.force_login(customer)

    response = client.get(
        reverse("transaction-history"),
        {"search": str(own.transaction_reference)[:10]},
    )

    assert response.status_code == 200
    assert response.context["page_obj"].paginator.count == 1
    assert response.context["page_obj"][0].pk == own.pk
    assert str(other.transaction_reference).encode() not in response.content
    type_response = client.get(
        reverse("transaction-history"),
        {"search": "Transfer"},
    )
    assert type_response.context["page_obj"].paginator.count == 1
    assert type_response.context["page_obj"][0].pk == own.pk


@pytest.mark.django_db
def test_history_search_and_row_title_support_simulator_merchant_names(
    client, customer, account
):
    payment = create_payment(
        customer=customer,
        account_id=account.pk,
        beneficiary_id=None,
        amount=Decimal("125.50"),
        merchant_code="SIM-GROCERY",
        idempotency_key="merchant-name-history-search",
    )
    client.force_login(customer)

    response = client.get(
        reverse("transaction-history"),
        {"search": "Sandbox Grocery Store"},
    )

    assert response.status_code == 200
    assert response.context["page_obj"].paginator.count == 1
    assert response.context["page_obj"][0].payment_id == payment.pk
    assert b"Sandbox Grocery Store" in response.content


@pytest.mark.django_db
def test_custom_date_range_rejects_end_before_start(client, customer, account):
    create_transaction(account, when=timezone.now())
    client.force_login(customer)

    response = client.get(
        reverse("transaction-history"),
        {
            "date_range": "custom",
            "start_date": "2026-11-20",
            "end_date": "2026-11-19",
        },
    )

    assert response.status_code == 200
    assert response.context["filter_form"].has_error("end_date")
    assert response.context["page_obj"].paginator.count == 0
    assert b"end date must be on or after the start date" in response.content.lower()


@pytest.mark.django_db
def test_preset_date_filters_use_local_calendar_boundaries(client, customer, account):
    today = timezone.localdate()
    month_start = today.replace(day=1)
    sample_dates = {
        today,
        today - timedelta(days=1),
        today - timedelta(days=6),
        today - timedelta(days=7),
        today - timedelta(days=29),
        today - timedelta(days=30),
        month_start,
        month_start - timedelta(days=1),
    }
    transactions_by_date = {
        day: create_transaction(account, when=local_datetime(day, time.min))
        for day in sample_dates
    }
    client.force_login(customer)

    filter_cases = {
        "today": lambda day: day == today,
        "yesterday": lambda day: day == today - timedelta(days=1),
        "last_7_days": lambda day: today - timedelta(days=6) <= day <= today,
        "last_30_days": lambda day: today - timedelta(days=29) <= day <= today,
        "this_month": lambda day: month_start <= day <= today,
    }
    for date_range, matches in filter_cases.items():
        response = client.get(
            reverse("transaction-history"), {"date_range": date_range}
        )
        expected = {
            item.pk for day, item in transactions_by_date.items() if matches(day)
        }
        actual = {item.pk for item in response.context["page_obj"]}
        assert actual == expected


@pytest.mark.django_db
def test_transaction_status_filter_is_independent_from_fraud_decision(
    client, customer, account
):
    payment = create_payment(
        customer=customer,
        account_id=account.pk,
        beneficiary_id=None,
        amount=Decimal("125.50"),
        merchant_code="SIM-GROCERY",
        idempotency_key="approved-but-not-failed",
    )
    client.force_login(customer)

    failed_response = client.get(
        reverse("transaction-history"),
        {"status": Transaction.Status.FAILED},
    )
    succeeded_response = client.get(
        reverse("transaction-history"),
        {"status": Transaction.Status.SUCCEEDED},
    )

    assert payment.fraud_decision == "APPROVE"
    assert failed_response.context["page_obj"].paginator.count == 0
    assert b"No transactions match these filters" in failed_response.content
    assert succeeded_response.context["page_obj"].paginator.count == 1


@pytest.mark.django_db
def test_history_pagination_starts_on_first_page_when_filters_are_submitted(client, customer, account):
    now = timezone.now()
    for offset in range(51):
        create_transaction(account, when=now - timedelta(minutes=offset))
    client.force_login(customer)

    second_page = client.get(reverse("transaction-history"), {"page": 2})
    filtered = client.get(
        reverse("transaction-history"),
        {
            "transaction_type": Transaction.Type.TRANSFER,
            "status": Transaction.Status.SUCCEEDED,
        },
    )

    assert second_page.context["page_obj"].number == 2
    assert filtered.context["page_obj"].number == 1


@pytest.mark.django_db
def test_history_shows_all_29_records_without_extra_page(client, customer, account):
    now = timezone.now()
    for offset in range(29):
        create_transaction(account, when=now - timedelta(days=offset))
    client.force_login(customer)

    response = client.get(reverse("transaction-history"))

    assert response.status_code == 200
    assert response.context["page_obj"].paginator.count == 29
    assert response.context["page_obj"].paginator.num_pages == 1
    assert len(response.context["page_obj"]) == 29
