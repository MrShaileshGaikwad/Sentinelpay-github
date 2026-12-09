from datetime import datetime
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from audit.models import AuditEvent
from banking.models import Transaction
from payments.services import create_payment


DAY = timezone.make_aware(datetime(2026, 10, 17, 14, 0))
NIGHT = timezone.make_aware(datetime(2026, 10, 17, 2, 0))


def create_payment_for_monitor(
    customer, account, beneficiary, *, amount="500.00", merchant="SIM-GROCERY",
    key, now=DAY,
):
    return create_payment(
        customer=customer,
        account_id=account.pk,
        beneficiary_id=beneficiary.pk,
        amount=Decimal(amount),
        merchant_code=merchant,
        idempotency_key=key,
        now=now,
    )


def superuser():
    return get_user_model().objects.create_superuser(
        username="monitor-admin",
        email="monitor@example.test",
        password="Secure-Monitor-Password-2026!",
    )


@pytest.mark.django_db
def test_superuser_monitor_metrics_filters_and_transaction_investigation(
    client, customer, account, old_beneficiary
):
    create_payment_for_monitor(customer, account, old_beneficiary, key="monitor-success")
    create_payment_for_monitor(
        customer,
        account,
        old_beneficiary,
        merchant="SIM-ERROR",
        key="monitor-failure",
    )
    held = create_payment_for_monitor(
        customer,
        account,
        old_beneficiary,
        amount="150000.00",
        key="monitor-review",
    )
    client.force_login(superuser())

    url = reverse("payments:fraud-center")
    response = client.get(url)

    assert response.status_code == 200
    metrics = response.context["metrics"]
    assert metrics["total"] == Transaction.objects.count() == 3
    assert metrics["succeeded"] == 1
    assert metrics["failed"] == 1
    assert metrics["pending"] == 0
    assert metrics["held"] == 1
    assert metrics["suspicious"] == 1
    assert metrics["investigation_required"] == 1
    assert metrics["total_amount"] == Decimal("151000.00")
    assert float(metrics["average_risk_score"]) == pytest.approx(16.6667, rel=1e-4)
    assert metrics["medium_risk"] == 1

    for outcome, expected_status in [
        ("SUCCESSFUL", Transaction.Status.SUCCEEDED),
        ("FAILED", Transaction.Status.FAILED),
        ("REVIEW_HOLD", Transaction.Status.HELD_FOR_REVIEW),
        ("SUSPICIOUS", Transaction.Status.HELD_FOR_REVIEW),
    ]:
        filtered = client.get(url, {"outcome": outcome})
        assert filtered.status_code == 200
        assert [row.transaction_status for row in filtered.context["transactions"]] == [
            expected_status
        ]

    detail = client.get(
        reverse(
            "payments:fraud-transaction",
            kwargs={"transaction_id": held.banking_transaction.pk},
        )
    )
    assert detail.status_code == 200
    assert b"Fraud risk score" in detail.content
    assert b"50/100" in detail.content
    assert b"MEDIUM" in detail.content
    assert b"REVIEW-HOLD" in detail.content
    assert b"R-01" not in detail.content
    assert AuditEvent.objects.filter(
        actor_id=client.session["_auth_user_id"],
        action="FRAUD_TRANSACTION_VIEWED",
        object_id=str(held.banking_transaction.pk),
    ).exists()


@pytest.mark.django_db
def test_superuser_high_risk_filter_uses_60_to_79_category(
    client, customer, account, old_beneficiary
):
    for index in range(3):
        create_payment_for_monitor(
            customer,
            account,
            old_beneficiary,
            merchant="SIM-ERROR",
            key=f"high-risk-failed-{index}",
            now=NIGHT,
        )
    high_risk = create_payment_for_monitor(
        customer,
        account,
        old_beneficiary,
        amount="150000.00",
        key="high-risk-60",
        now=NIGHT,
    )
    assert high_risk.fraud_score == 60

    client.force_login(superuser())
    response = client.get(
        reverse("payments:fraud-center"), {"outcome": "HIGH_RISK"}
    )

    assert response.status_code == 200
    assert [row.pk for row in response.context["transactions"]] == [
        high_risk.banking_transaction.pk
    ]
    assert response.context["metrics"]["high_risk"] == 1
