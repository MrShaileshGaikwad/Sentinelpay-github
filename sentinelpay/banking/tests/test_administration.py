from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from audit.models import AuditEvent
from banking.models import Transaction


@pytest.mark.django_db
def test_superuser_administration_lists_selected_project_records(
    client, customer, account
):
    admin_user = get_user_model().objects.create_superuser(
        username="operations-admin",
        email="operations@example.test",
        password="Secure-Admin-Password-2026!",
    )
    record = Transaction.objects.create(
        account=account,
        transaction_type=Transaction.Type.TRANSFER,
        description="Administration sample transfer",
        amount=Decimal("125.00"),
        currency="INR",
        transaction_status=Transaction.Status.SUCCEEDED,
    )
    AuditEvent.objects.create(
        actor=admin_user,
        action="ADMINISTRATION_TEST_EVENT",
        object_type="Transaction",
        object_id=str(record.pk),
        metadata={"amount": "125.00"},
    )
    client.force_login(admin_user)
    url = reverse("administration")

    overview = client.get(url)
    users = client.get(url, {"section": "users", "q": customer.username})
    accounts = client.get(url, {"section": "accounts", "q": customer.username})
    transactions = client.get(
        url, {"section": "transactions", "q": "Administration sample"}
    )
    audit = client.get(url, {"section": "audit", "q": "ADMINISTRATION_TEST_EVENT"})

    assert overview.status_code == 200
    assert overview.context["user_count"] == 2
    assert users.context["page_obj"].paginator.count == 1
    assert customer.username.encode() in users.content
    assert accounts.context["page_obj"].paginator.count == 1
    assert account.masked_ref.encode() in accounts.content
    assert transactions.context["page_obj"].paginator.count == 1
    assert f"#{record.pk}".encode() in transactions.content
    assert audit.context["page_obj"].paginator.count == 1
    assert b"ADMINISTRATION_TEST_EVENT" in audit.content


@pytest.mark.django_db
def test_administration_workspace_is_superuser_only(client, customer):
    client.force_login(customer)

    response = client.get(reverse("administration"))
    dashboard = client.get(reverse("dashboard"))

    assert response.status_code == 403
    assert b"Administration" not in dashboard.content


@pytest.mark.django_db
def test_administration_pagination_keeps_section_and_search(client, account):
    admin_user = get_user_model().objects.create_superuser(
        username="paging-admin",
        email="paging@example.test",
        password="Secure-Admin-Password-2026!",
    )
    Transaction.objects.bulk_create(
        [
            Transaction(
                account=account,
                transaction_type=Transaction.Type.TRANSFER,
                description=f"pagination-marker-{index}",
                amount=Decimal("10.00"),
                currency="INR",
                transaction_status=Transaction.Status.SUCCEEDED,
            )
            for index in range(26)
        ]
    )
    client.force_login(admin_user)

    response = client.get(
        reverse("administration"),
        {"section": "transactions", "q": "pagination-marker", "page": 2},
    )

    assert response.context["page_obj"].number == 2
    assert b"section=transactions&amp;q=pagination-marker&amp;page=1" in response.content
