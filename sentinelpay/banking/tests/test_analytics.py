from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from payments.models import Payment
from payments.services import create_payment


def make_payment(customer, account, *, key, amount="500.00", when=None):
    return create_payment(
        customer=customer,
        account_id=account.pk,
        beneficiary_id=None,
        amount=Decimal(amount),
        merchant_code="SIM-GROCERY",
        idempotency_key=key,
        now=when or timezone.now(),
    )


@pytest.mark.django_db
def test_dashboard_analytics_are_period_filtered_and_customer_scoped(
    client, customer, account, other_customer
):
    today = timezone.localdate()
    now = timezone.make_aware(datetime.combine(today, time(12)))
    own = make_payment(customer, account, key="own-analytics", when=now)
    own.fraud_score = 45
    own.fraud_decision = "STEP_UP"
    own.status = Payment.Status.HELD_FOR_REVIEW
    own.save(update_fields=["fraud_score", "fraud_decision", "status"])

    other_account = type(account).objects.create(
        owner=other_customer,
        account_ref="OTHER-ANALYTICS",
        balance=Decimal("1000.00"),
    )
    make_payment(other_customer, other_account, key="other-analytics", when=now)
    client.force_login(customer)

    response = client.get(reverse("dashboard"), {"period": "7d"})

    assert response.status_code == 200
    assert b"data-analytics-line-chart" not in response.content
    assert b"data-risk-pie-chart" in response.content
    analytics = response.context["analytics"]
    assert analytics["summary"]["total"] == 1
    assert analytics["summary"]["flagged"] == 1
    assert analytics["summary"]["under_review"] == 1
    assert analytics["assessed_count"] == 1
    assert analytics["distribution"][1]["count"] == 1
    assert sum(point["total"] for point in analytics["chart_points"]) == 1
    assert sum(point["flagged"] for point in analytics["chart_points"]) == 1


@pytest.mark.django_db
def test_custom_date_range_updates_customer_analytics(client, customer, account):
    today = timezone.localdate()
    now = timezone.make_aware(datetime.combine(today, time(12)))
    old = now - timedelta(days=8)
    make_payment(customer, account, key="recent-custom", when=now)
    make_payment(customer, account, key="old-custom", when=old)
    client.force_login(customer)

    response = client.get(
        reverse("dashboard"),
        {
            "period": "custom",
            "start_date": today.isoformat(),
            "end_date": today.isoformat(),
        },
    )

    assert response.status_code == 200
    assert response.context["analytics"]["summary"]["total"] == 1
    assert len(response.context["analytics"]["chart_points"]) == 1


@pytest.mark.django_db
def test_risk_scoring_page_and_csv_only_include_customer_payments(
    client, customer, account, other_customer
):
    own = make_payment(customer, account, key="own-risk-list")
    own.fraud_score = 15
    own.save(update_fields=["fraud_score"])
    other_account = type(account).objects.create(
        owner=other_customer,
        account_ref="OTHER-RISK-LIST",
        balance=Decimal("1000.00"),
    )
    other = make_payment(other_customer, other_account, key="other-risk-list")
    other.fraud_score = 15
    other.save(update_fields=["fraud_score"])
    client.force_login(customer)

    page = client.get(reverse("risk-scoring"), {"period": "90d"})
    export = client.get(reverse("analytics-csv"), {"period": "90d"})

    assert page.status_code == 200
    assert page.context["analytics"]["assessed_count"] == 1
    assert b"data-risk-pie-chart" in page.content
    assert b"risk-pie-color-low" in page.content
    assert str(own.public_ref).encode() in page.content
    assert str(other.public_ref).encode() not in page.content
    assert export.status_code == 200
    assert str(own.public_ref).encode() not in export.content
    assert b"Transaction count" in export.content
    assert b"OTHER-RISK-LIST" not in export.content


@pytest.mark.django_db
def test_risk_scoring_requires_authentication(client):
    response = client.get(reverse("risk-scoring"))

    assert response.status_code == 302
    assert response["Location"].startswith(reverse("login"))
