from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from audit.models import AuditEvent
from banking.models import BankAccount, BankBranch, Beneficiary, Customer, Transaction
from payments.models import LedgerEntry, Payment
from payments.services import IdempotencyConflict, InsufficientFunds, PaymentError, create_payment
from payments.states import InvalidTransition, transition


# Fixed evaluation time (14:00 IST) so the night-time rule never depends on the real clock.
NOON = timezone.make_aware(datetime(2026, 10, 17, 14, 0))


def pay(customer, account, beneficiary=None, amount="500.00", merchant="SIM-GROCERY", key="key-1", now=NOON):
    return create_payment(
        customer=customer,
        account_id=account.pk,
        beneficiary_id=beneficiary.pk if beneficiary else None,
        amount=Decimal(amount),
        merchant_code=merchant,
        idempotency_key=key,
        now=now,
    )


def balance(account):
    account.refresh_from_db()
    return account.balance


def create_internal_beneficiary(owner, destination, created_at=None):
    return Beneficiary.objects.create(
        owner=owner,
        beneficiary_type=Beneficiary.BeneficiaryType.INTERNAL,
        destination_account=destination,
        name=destination.account_holder_name,
        destination_ref=destination.account_ref,
        bank_name=destination.bank_name,
        bank_code=destination.ifsc_code,
        verification_status=Beneficiary.VerificationStatus.VERIFIED,
        created_at=created_at or NOON - timedelta(days=30),
    )


@pytest.mark.django_db
def test_successful_payment_debits_once_and_records_ledger(customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary)
    assert p.status == Payment.Status.SUCCEEDED
    assert p.gateway_code == "SIM_SUCCESS"
    assert balance(account) == Decimal("249500.00")
    account.refresh_from_db()
    assert account.ledger_balance == Decimal("249500.00")
    assert LedgerEntry.objects.filter(payment=p).count() == 1
    assert LedgerEntry.objects.get(payment=p).amount == Decimal("-500.00")
    transaction_record = Transaction.objects.get(payment=p)
    assert transaction_record.transaction_status == Transaction.Status.SUCCEEDED
    assert transaction_record.transaction_type == Transaction.Type.TRANSFER
    assert transaction_record.amount == Decimal("500.00")
    assert transaction_record.beneficiary == old_beneficiary
    assert transaction_record.processed_at is not None
    assert timezone.is_aware(transaction_record.processed_at)
    assert transaction_record.processing_time_ms is not None
    assert transaction_record.processing_time_ms >= 0


@pytest.mark.django_db
def test_internal_beneficiary_is_available_in_payment_form(
    client, customer, other_customer
):
    branch = BankBranch.objects.get(branch_code="00001")
    destination = BankAccount.objects.create(
        owner=other_customer,
        account_ref="100000000021",
        branch=branch,
        account_type=BankAccount.AccountType.SAVINGS,
        balance=Decimal("1000.00"),
    )
    beneficiary = create_internal_beneficiary(customer, destination)
    client.force_login(customer)

    response = client.get(
        reverse("payments:new"),
        {"beneficiary": beneficiary.pk},
    )

    choices = {
        str(value): label
        for value, label in response.context["form"].fields["beneficiary"].choices
        if value
    }
    assert str(beneficiary.pk) in choices
    assert "SentinelPay customer" in choices[str(beneficiary.pk)]
    assert str(response.context["form"]["beneficiary"].value()) == str(beneficiary.pk)
    assert response.context["form"]["merchant_code"].value() == "SIM-BANK-TRANSFER"
    assert b"Internal SentinelPay transfer" in response.content


@pytest.mark.django_db
def test_internal_transfer_moves_funds_to_recipient_atomically(
    customer, other_customer, account
):
    branch = BankBranch.objects.get(branch_code="00001")
    destination = BankAccount.objects.create(
        owner=other_customer,
        account_ref="100000000022",
        branch=branch,
        account_type=BankAccount.AccountType.SAVINGS,
        balance=Decimal("1000.00"),
    )
    beneficiary = create_internal_beneficiary(customer, destination)

    payment = pay(
        customer,
        account,
        beneficiary,
        amount="25.00",
        merchant="SIM-DECLINE",
        key="internal-transfer",
    )
    retry = pay(
        customer,
        account,
        beneficiary,
        amount="25.00",
        merchant="SIM-GROCERY",
        key="internal-transfer",
    )

    assert retry.pk == payment.pk
    assert Payment.objects.count() == 1
    assert payment.status == Payment.Status.SUCCEEDED
    assert payment.merchant_code == "SIM-BANK-TRANSFER"
    assert payment.gateway_code == "INTERNAL_TRANSFER"
    assert balance(account) == Decimal("249975.00")
    assert balance(destination) == Decimal("1025.00")
    account.refresh_from_db()
    destination.refresh_from_db()
    assert account.ledger_balance == Decimal("249975.00")
    assert destination.ledger_balance == Decimal("1025.00")
    entries = list(LedgerEntry.objects.filter(payment=payment).order_by("amount"))
    assert [entry.amount for entry in entries] == [
        Decimal("-25.00"),
        Decimal("25.00"),
    ]

    sender_transaction = Transaction.objects.get(payment=payment)
    recipient_transaction = Transaction.objects.get(account=destination)
    assert sender_transaction.transaction_status == Transaction.Status.SUCCEEDED
    assert recipient_transaction.transaction_status == Transaction.Status.SUCCEEDED
    assert recipient_transaction.payment_id is None
    assert str(payment.public_ref) in recipient_transaction.description


@pytest.mark.django_db
def test_internal_transfer_payment_page_confirms_and_shows_internal_receipt(
    client, customer, other_customer, account
):
    branch = BankBranch.objects.get(branch_code="00001")
    destination = BankAccount.objects.create(
        owner=other_customer,
        account_ref="100000000025",
        branch=branch,
        account_type=BankAccount.AccountType.SAVINGS,
        balance=Decimal("1000.00"),
    )
    beneficiary = create_internal_beneficiary(customer, destination)
    client.force_login(customer)

    response = client.get(
        reverse("payments:new"),
        {"beneficiary": beneficiary.pk},
    )
    assert str(response.context["form"]["beneficiary"].value()) == str(beneficiary.pk)

    response = client.post(reverse("payments:new"), {
        "recipient_method": "saved",
        "source_account": account.pk,
        "beneficiary": beneficiary.pk,
        "amount": "25.00",
        "merchant_code": "SIM-GROCERY",
        "idempotency_key": "internal-payment-page",
    })
    assert response.status_code == 302
    review = client.get(reverse("payments:review"))
    assert b"funds are moved from your account to this SentinelPay customer's account" in review.content
    response = client.post(reverse("payments:review"), {"confirm": "yes"})

    assert response.status_code == 302
    receipt = client.get(response["Location"])
    assert b"Internal SentinelPay transfer" in receipt.content
    assert b"100000000025" not in receipt.content
    assert b"****0025" in receipt.content
    assert balance(account) == Decimal("249975.00")
    assert balance(destination) == Decimal("1025.00")


@pytest.mark.django_db
def test_internal_transfer_held_by_fraud_does_not_move_funds(
    customer, other_customer, account
):
    branch = BankBranch.objects.get(branch_code="00001")
    destination = BankAccount.objects.create(
        owner=other_customer,
        account_ref="100000000023",
        branch=branch,
        account_type=BankAccount.AccountType.SAVINGS,
        balance=Decimal("1000.00"),
    )
    beneficiary = create_internal_beneficiary(customer, destination)

    payment = pay(
        customer,
        account,
        beneficiary,
        amount="150000.00",
        key="held-internal-transfer",
    )

    assert payment.status == Payment.Status.HELD_FOR_REVIEW
    assert balance(account) == Decimal("250000.00")
    assert balance(destination) == Decimal("1000.00")
    assert not LedgerEntry.objects.filter(payment=payment).exists()
    assert not Transaction.objects.filter(account=destination).exists()


@pytest.mark.django_db
def test_internal_transfer_rejects_unavailable_recipient_account(
    customer, other_customer, account
):
    branch = BankBranch.objects.get(branch_code="00001")
    destination = BankAccount.objects.create(
        owner=other_customer,
        account_ref="100000000024",
        branch=branch,
        account_type=BankAccount.AccountType.SAVINGS,
        balance=Decimal("1000.00"),
        account_status=BankAccount.AccountStatus.FROZEN,
    )
    beneficiary = create_internal_beneficiary(customer, destination)

    with pytest.raises(PaymentError, match="recipient account is not available"):
        pay(customer, account, beneficiary, amount="25.00", key="frozen-recipient")

    assert Payment.objects.count() == 0
    assert balance(account) == Decimal("250000.00")
    assert balance(destination) == Decimal("1000.00")


@pytest.mark.django_db
def test_new_account_uses_supplied_available_balance_as_initial_ledger_balance(customer):
    new_account = BankAccount.objects.create(
        owner=customer,
        account_ref="T-OPENING",
        balance=Decimal("1200.00"),
    )

    assert new_account.ledger_balance == Decimal("1200.00")


@pytest.mark.django_db
def test_fraud_result_is_stored_with_ruleset_version(customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary)
    assert p.fraud_score == 0
    assert p.fraud_decision == "APPROVE"
    assert p.fraud_ruleset_version == "1.0.0"
    assert len(p.fraud_reasons) == 8
    rules = {rule["rule_id"]: rule for rule in p.fraud_reasons}
    assert rules["R-01"]["evaluated"] is True
    assert rules["R-01"]["triggered"] is False
    assert rules["R-02"]["evaluated"] is False
    assert rules["R-07"]["evaluated"] is False
    assert rules["R-08"]["evaluated"] is False


@pytest.mark.django_db
def test_same_key_same_request_returns_original_without_second_debit(customer, account, old_beneficiary):
    first = pay(customer, account, old_beneficiary)
    second = pay(customer, account, old_beneficiary)
    assert first.pk == second.pk
    assert Payment.objects.count() == 1
    assert balance(account) == Decimal("249500.00")


@pytest.mark.django_db
def test_same_key_different_request_is_rejected(customer, account, old_beneficiary):
    pay(customer, account, old_beneficiary, amount="500.00")
    with pytest.raises(IdempotencyConflict):
        pay(customer, account, old_beneficiary, amount="600.00")
    assert balance(account) == Decimal("249500.00")


@pytest.mark.django_db
def test_gateway_decline_does_not_debit(customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary, merchant="SIM-DECLINE")
    assert p.status == Payment.Status.FAILED
    assert p.gateway_code == "SIM_DECLINED"
    assert balance(account) == Decimal("250000.00")
    assert not LedgerEntry.objects.filter(payment=p).exists()
    transaction_record = Transaction.objects.get(payment=p)
    assert transaction_record.processed_at is not None
    assert transaction_record.processing_time_ms is not None
    assert transaction_record.transaction_status == Transaction.Status.FAILED


@pytest.mark.django_db
def test_gateway_timeout_is_unknown_not_success_and_retry_does_not_debit(client, customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary, merchant="SIM-TIMEOUT", key="timeout-1")
    assert p.status == Payment.Status.UNKNOWN
    assert p.fraud_score == 0
    assert p.fraud_decision == "APPROVE"
    assert balance(account) == Decimal("250000.00")
    retry = pay(customer, account, old_beneficiary, merchant="SIM-TIMEOUT", key="timeout-1")
    assert retry.pk == p.pk
    assert retry.status == Payment.Status.UNKNOWN
    assert balance(account) == Decimal("250000.00")
    transaction_record = Transaction.objects.get(payment=p)
    assert transaction_record.transaction_status == Transaction.Status.UNKNOWN
    assert transaction_record.processed_at is not None
    assert transaction_record.processing_time_ms is not None
    client.force_login(customer)
    detail = client.get(reverse("payments:detail", kwargs={"public_ref": p.public_ref}))
    history = client.get(reverse("transaction-history"))
    assert b"The simulator timed out" in detail.content
    assert b">0</strong>/100" in history.content


@pytest.mark.django_db
def test_gateway_error_fails_without_debit(customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary, merchant="SIM-ERROR")
    assert p.status == Payment.Status.FAILED
    assert p.fraud_score == 0
    assert p.fraud_decision == "APPROVE"
    assert balance(account) == Decimal("250000.00")


@pytest.mark.django_db
def test_insufficient_balance_creates_no_payment(customer, account, old_beneficiary):
    account.balance = Decimal("100.00")
    account.save()
    with pytest.raises(InsufficientFunds):
        pay(customer, account, old_beneficiary, amount="500.00")
    assert Payment.objects.count() == 0


@pytest.mark.django_db
def test_frozen_account_cannot_make_payment(customer, account, old_beneficiary):
    account.account_status = BankAccount.AccountStatus.FROZEN
    account.save(update_fields=["account_status"])

    with pytest.raises(PaymentError, match="active account"):
        pay(customer, account, old_beneficiary)

    assert Payment.objects.count() == 0


@pytest.mark.django_db
def test_high_risk_payment_is_held_without_debit(customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary, amount="150000.00")
    assert p.fraud_decision == "STEP_UP"
    assert p.displayed_fraud_decision == "REVIEW-HOLD"
    assert p.fraud_risk_category == "MEDIUM"
    assert p.status == Payment.Status.HELD_FOR_REVIEW
    assert Transaction.objects.get(payment=p).risk_score == p.fraud_score
    assert balance(account) == Decimal("250000.00")
    assert p.fraud_case.status == "NEW"
    assert p.fraud_case.severity == "MEDIUM"


@pytest.mark.django_db
def test_review_score_is_held_and_high_risk_category_uses_proposed_bands(
    customer, account, old_beneficiary
):
    night = timezone.make_aware(datetime(2026, 10, 17, 2, 0))
    for index in range(3):
        pay(
            customer,
            account,
            old_beneficiary,
            merchant="SIM-ERROR",
            key=f"failed-before-review-{index}",
            now=night,
        )

    payment = pay(
        customer,
        account,
        old_beneficiary,
        amount="150000.00",
        key="high-risk-review-hold",
        now=night,
    )

    assert payment.fraud_score == 60
    assert payment.fraud_decision == "REVIEW"
    assert payment.displayed_fraud_decision == "REVIEW-HOLD"
    assert payment.fraud_risk_category == "HIGH"
    assert payment.status == Payment.Status.HELD_FOR_REVIEW
    assert Transaction.objects.get(payment=payment).risk_score == payment.fraud_score


@pytest.mark.django_db
def test_critical_fraud_decision_is_rejected_without_debit(customer, account, old_beneficiary):
    night = timezone.make_aware(datetime(2026, 10, 17, 2, 0))
    for index in range(5):
        pay(customer, account, old_beneficiary, key=f"history-{index}", now=night)
    balance_after_history = balance(account)
    fresh_beneficiary = Beneficiary.objects.create(
        owner=customer, name="New Payee", destination_ref="T-NEW",
        created_at=night - timedelta(hours=1),
    )

    payment = pay(
        customer, account, fresh_beneficiary, amount="150000.00",
        key="critical-risk", now=night,
    )

    assert payment.fraud_score >= 80
    assert payment.fraud_decision == "DECLINE"
    assert payment.displayed_fraud_decision == "DECLINE"
    assert payment.fraud_risk_category == "CRITICAL"
    assert payment.status == Payment.Status.REJECTED
    assert payment.fraud_case.severity == "CRITICAL"
    assert not LedgerEntry.objects.filter(payment=payment).exists()
    assert balance(account) == balance_after_history


@pytest.mark.django_db
def test_new_beneficiary_adds_risk_points(customer, account):
    fresh = Beneficiary.objects.create(
        owner=customer, name="New Payee", destination_ref="T-NEW",
        created_at=NOON - timedelta(hours=2),
    )
    p = pay(customer, account, fresh, amount="500.00")
    assert p.fraud_score == 15
    assert any(r["rule_id"] == "R-05" for r in p.fraud_reasons)


@pytest.mark.django_db
def test_payment_at_night_adds_time_risk(customer, account, old_beneficiary):
    night = timezone.make_aware(datetime(2026, 10, 17, 2, 30))
    p = pay(customer, account, old_beneficiary, now=night)
    assert any(r["rule_id"] == "R-06" for r in p.fraud_reasons)
    assert p.fraud_score == 10


@pytest.mark.django_db
def test_cannot_pay_from_another_customers_account(customer, other_customer, account, old_beneficiary):
    with pytest.raises(PaymentError):
        pay(other_customer, account)
    assert Payment.objects.count() == 0


@pytest.mark.django_db
def test_cannot_use_another_customers_beneficiary(customer, other_customer, account):
    foreign = Beneficiary.objects.create(owner=other_customer, name="X", destination_ref="X")
    with pytest.raises(PaymentError):
        pay(customer, account, foreign)


@pytest.mark.django_db
def test_project_wide_beneficiary_can_be_used_by_any_customer(customer, other_customer, account):
    shared = Beneficiary.objects.create(owner=None, name="Shared Utility", destination_ref="SHARED")
    other_account = BankAccount.objects.create(
        owner=other_customer, account_ref="T-OTHER", balance=Decimal("1000.00"),
        ledger_balance=Decimal("1000.00"),
    )
    payment = pay(other_customer, other_account, shared)
    assert payment.beneficiary == shared


@pytest.mark.django_db
def test_database_rejects_duplicate_ledger_posting(customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary)
    with pytest.raises(IntegrityError), transaction.atomic():
        LedgerEntry.objects.create(account=account, payment=p, amount=Decimal("-500.00"))


@pytest.mark.django_db
def test_database_rejects_negative_balance(account):
    with pytest.raises(IntegrityError), transaction.atomic():
        BankAccount.objects.filter(pk=account.pk).update(balance=Decimal("-1.00"))


@pytest.mark.django_db
def test_terminal_state_cannot_transition(customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary)
    with pytest.raises(InvalidTransition):
        transition(p, Payment.Status.SUBMITTED)


@pytest.mark.django_db
def test_successful_payment_writes_audit_events_with_correlation_id(customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary)
    events = AuditEvent.objects.filter(correlation_id=p.public_ref)
    actions = set(events.values_list("action", flat=True))
    assert {
        "FRAUD_EVALUATED",
        "FRAUD_DECISION_RECORDED",
        "TRANSACTION_CREATED",
        "TRANSACTION_STATUS_CHANGED",
        "TRANSACTION_PROCESSING_COMPLETED",
        "PAYMENT_SUCCEEDED",
    } <= actions
    assert {"REQUEST_VALIDATED", "AUTHORIZATION_VERIFIED", "BALANCE_CHECKED", "IDEMPOTENCY_CHECKED"} <= actions
    lifecycle_events = events.filter(object_type="Transaction")
    for event in lifecycle_events:
        assert not {"password", "token", "account_number"} & event.metadata.keys()


@pytest.mark.django_db
def test_audit_rows_cannot_be_updated(customer, account, old_beneficiary):
    pay(customer, account, old_beneficiary)
    event = AuditEvent.objects.first()
    event.action = "TAMPERED"
    with pytest.raises(RuntimeError):
        event.save()


@pytest.mark.django_db
def test_processing_duration_uses_monotonic_timer(customer, account, old_beneficiary, monkeypatch):
    ticks = iter((1_000_000_000, 1_017_000_000))
    monkeypatch.setattr("payments.services.perf_counter_ns", lambda: next(ticks))

    payment = pay(customer, account, old_beneficiary, key="monotonic-duration")

    record = Transaction.objects.get(payment=payment)
    assert record.processing_time_ms == 17
    completion = AuditEvent.objects.get(
        object_type="Transaction",
        object_id=str(record.pk),
        action="TRANSACTION_PROCESSING_COMPLETED",
    )
    assert completion.metadata["processing_time_ms"] == 17


# ----- HTTP layer -----

@pytest.mark.django_db
def test_dashboard_requires_login(client):
    response = client.get(reverse("dashboard"))
    assert response.status_code == 302
    assert "/login/" in response["Location"]


@pytest.mark.django_db
def test_login_and_registration_pages_link_to_each_other(client):
    response = client.get(reverse("login"))
    assert response.status_code == 200
    assert b"Create an account" in response.content

    response = client.get(reverse("register"))
    assert response.status_code == 200
    assert b"Log in to your existing account" in response.content


@pytest.mark.django_db
def test_login_authenticates_existing_user_with_django_password_hash(
    client, customer, account
):
    password = "Test-pass-12345"
    assert customer.password != password
    assert customer.check_password(password)

    response = client.post(reverse("login"), {
        "username": customer.username,
        "password": password,
    })

    assert response.status_code == 302
    assert response.url == reverse("dashboard")
    assert int(client.session["_auth_user_id"]) == customer.pk
    assert client.get(reverse("dashboard")).status_code == 200
    account.refresh_from_db()
    assert account.balance == Decimal("250000.00")
    assert not Transaction.objects.filter(
        account=account,
        transaction_type=Transaction.Type.SYSTEM_CREDIT,
    ).exists()


@pytest.mark.django_db
def test_login_rejects_invalid_password_without_authenticating(client, customer):
    response = client.post(reverse("login"), {
        "username": customer.username,
        "password": "not-the-right-password",
    })

    assert response.status_code == 200
    assert b"Username or password is incorrect" in response.content
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_registration_creates_customer_and_signs_user_in(client):
    response = client.post(reverse("register"), {
        "username": "new.customer",
        "first_name": "Mira",
        "last_name": "Shah",
        "email": "mira@example.in",
        "password1": "Secure-Unique-Password-2026!",
        "password2": "Secure-Unique-Password-2026!",
    })

    assert response.status_code == 302
    assert response.url == reverse("dashboard")
    user = get_user_model().objects.get(username="new.customer")
    profile = Customer.objects.get(user=user)
    assert profile.full_name == "Mira Shah"
    assert profile.email == "mira@example.in"
    assert user.check_password("Secure-Unique-Password-2026!")
    assert int(client.session["_auth_user_id"]) == user.pk
    account = BankAccount.objects.get(owner=user)
    assert account.account_type == BankAccount.AccountType.SAVINGS
    assert account.account_ref.isdigit()
    assert len(account.account_ref) == 12
    assert account.branch.ifsc_code == "SENT0000001"
    assert account.bank_name == "SentinelPay Bank"
    assert account.branch_name == "Pune Main Branch"
    assert account.account_holder_name == "Mira Shah"
    assert account.cif_number == profile.customer_number
    assert account.currency == "INR"
    assert account.balance == Decimal("500000.00")
    assert account.ledger_balance == Decimal("500000.00")
    assert account.account_status == BankAccount.AccountStatus.ACTIVE
    assert account.debit_card_expiry_date is None
    initial_credit = Transaction.objects.get(account=account)
    assert initial_credit.transaction_type == Transaction.Type.SYSTEM_CREDIT
    assert initial_credit.description == "Initial Account Credit"
    assert initial_credit.amount == Decimal("500000.00")
    assert initial_credit.transaction_status == Transaction.Status.SUCCEEDED
    assert AuditEvent.objects.get(
        object_type="Transaction",
        object_id=str(initial_credit.pk),
        action="SYSTEM_ACCOUNT_CREDITED",
    ).metadata["customer_id"] == user.pk

    payment_page = client.get(reverse("payments:new"))
    source_field = payment_page.context["form"].fields["source_account"]
    assert source_field.queryset.get() == account
    assert b"INR 500,000.00 available" in payment_page.content

    client.get(reverse("register"))
    client.get(reverse("dashboard"))
    assert Transaction.objects.filter(
        account=account,
        transaction_type=Transaction.Type.SYSTEM_CREDIT,
    ).count() == 1
    account.refresh_from_db()
    assert account.balance == Decimal("500000.00")


@pytest.mark.django_db
def test_registration_rejects_mismatched_passwords(client):
    response = client.post(reverse("register"), {
        "username": "new.customer",
        "first_name": "Mira",
        "last_name": "Shah",
        "email": "mira@example.in",
        "password1": "Secure-Unique-Password-2026!",
        "password2": "Different-Password-2026!",
    })

    assert response.status_code == 200
    assert response.context["form"].errors["password2"]
    assert not get_user_model().objects.filter(username="new.customer").exists()


@pytest.mark.django_db
def test_source_account_choices_include_balance_for_active_owned_accounts(
    client, customer, account
):
    client.force_login(customer)

    response = client.get(reverse("payments:new"))

    source_field = response.context["form"].fields["source_account"]
    assert list(source_field.queryset) == [account]
    assert b"INR 250,000.00 available" in response.content


@pytest.mark.django_db
def test_transaction_history_requires_login_and_only_shows_customer_payments(
    client, customer, other_customer, account
):
    pay(customer, account, merchant="SIM-GROCERY")
    other_account = BankAccount.objects.create(
        owner=other_customer, account_ref="T-OTHER", balance=Decimal("1000.00")
    )
    pay(other_customer, other_account, merchant="SIM-ERROR")

    response = client.get(reverse("payments:list"))
    assert response.status_code == 302
    assert "/login/" in response["Location"]

    client.force_login(customer)
    response = client.get(reverse("payments:list"))
    assert response.status_code == 200
    assert b"SIM-GROCERY" in response.content
    assert b"SIM-ERROR" not in response.content


@pytest.mark.django_db
def test_transaction_history_shows_imported_records_only_for_the_owner(
    client, customer, other_customer, account
):
    Transaction.objects.create(
        account=account,
        transaction_type=Transaction.Type.DEPOSIT,
        description="Imported MyBank deposit",
        amount=Decimal("1200.00"),
        currency="INR",
        transaction_status=Transaction.Status.SUCCEEDED,
        channel="LEGACY_IMPORT",
    )
    other_account = BankAccount.objects.create(
        owner=other_customer, account_ref="T-OTHER", balance=Decimal("1000.00")
    )
    Transaction.objects.create(
        account=other_account,
        transaction_type=Transaction.Type.WITHDRAWAL,
        description="Private imported withdrawal",
        amount=Decimal("100.00"),
        currency="INR",
        transaction_status=Transaction.Status.FAILED,
        channel="LEGACY_IMPORT",
    )

    response = client.get(reverse("transaction-history"))
    assert response.status_code == 302
    assert "/login/" in response["Location"]

    client.force_login(customer)
    response = client.get(reverse("transaction-history"))

    assert response.status_code == 200
    assert b"Imported MyBank deposit" in response.content
    assert b"Imported demonstration record" in response.content
    assert b"Private imported withdrawal" not in response.content


@pytest.mark.django_db
def test_recent_transaction_api_requires_authentication_and_scopes_results(
    client, customer, other_customer, account
):
    own_payment = pay(customer, account, key="api-own")
    other_account = BankAccount.objects.create(
        owner=other_customer, account_ref="T-API-OTHER", balance=Decimal("1000.00")
    )
    other_payment = pay(
        other_customer, other_account, merchant="SIM-ERROR", key="api-other"
    )

    response = client.get(reverse("recent-transactions-api"))
    assert response.status_code == 401
    assert response.json() == {"detail": "Authentication required."}

    client.force_login(customer)
    response = client.get(reverse("recent-transactions-api"))

    assert response.status_code == 200
    assert response["Cache-Control"] == "max-age=0, no-cache, no-store, must-revalidate, private"
    results = response.json()["results"]
    assert len(results) == 1
    assert results[0]["status"] == Transaction.Status.SUCCEEDED
    assert results[0]["processing_time_ms"] is not None
    assert results[0]["created_at"]
    assert results[0]["processed_at"]
    assert results[0]["fraud_decision"] == own_payment.fraud_decision
    assert str(other_payment.banking_transaction.transaction_reference) not in {
        item["reference"] for item in results
    }


@pytest.mark.django_db
def test_recent_transaction_api_rejects_non_get_methods(client, customer):
    client.force_login(customer)

    response = client.post(reverse("recent-transactions-api"))

    assert response.status_code == 405


@pytest.mark.django_db
def test_dashboard_exposes_live_monitor_fields_and_poll_interval(client, customer):
    client.force_login(customer)

    response = client.get(reverse("dashboard"))

    assert response.status_code == 200
    assert response.context["transaction_poll_interval_ms"] == 5000
    assert b"Processing" in response.content
    assert b"Fraud outcome" in response.content
    assert b"/api/transactions/recent/" in response.content


@pytest.mark.django_db
def test_customer_cannot_view_another_customers_payment(client, customer, other_customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary)
    client.force_login(other_customer)
    response = client.get(reverse("payments:detail", kwargs={"public_ref": p.public_ref}))
    assert response.status_code == 404


@pytest.mark.django_db
def test_form_only_offers_own_accounts(client, customer, other_customer, account, old_beneficiary):
    BankAccount.objects.create(
        owner=other_customer, account_ref="T-OTHER", balance=Decimal("1.00"),
        ledger_balance=Decimal("1.00"),
    )
    client.force_login(customer)
    response = client.get(reverse("payments:new"))
    choices = [str(c[0]) for c in response.context["form"].fields["source_account"].choices if c[0]]
    assert str(account.pk) in choices
    assert all(BankAccount.objects.get(pk=int(c)).owner == customer for c in choices)


@pytest.mark.django_db
def test_payment_form_explains_when_user_has_no_accounts_or_beneficiaries(client, customer):
    client.force_login(customer)

    response = client.get(reverse("payments:new"))

    assert response.status_code == 200
    assert "No active accounts are linked to this user." in response.context["form"].fields[
        "source_account"
    ].help_text
    assert "No active beneficiaries are available." in response.context["form"].fields[
        "beneficiary"
    ].help_text
    assert b'name="beneficiary"' in response.content
    assert b"merchant payment without selecting one" in response.content


@pytest.mark.django_db
def test_payment_form_excludes_inactive_accounts_and_beneficiaries(
    client, customer, account, old_beneficiary
):
    frozen = BankAccount.objects.create(
        owner=customer,
        account_ref="T-FROZEN",
        balance=Decimal("1000.00"),
        ledger_balance=Decimal("1000.00"),
        account_status=BankAccount.AccountStatus.FROZEN,
    )
    inactive = Beneficiary.objects.create(
        owner=customer,
        name="Inactive Payee",
        destination_ref="T-INACTIVE",
        is_active=False,
    )
    client.force_login(customer)

    response = client.get(reverse("payments:new"))

    account_choices = {
        str(value) for value, _ in response.context["form"].fields["source_account"].choices
        if value
    }
    beneficiary_choices = {
        str(value) for value, _ in response.context["form"].fields["beneficiary"].choices
        if value
    }
    assert str(account.pk) in account_choices
    assert str(frozen.pk) not in account_choices
    assert str(old_beneficiary.pk) in beneficiary_choices
    assert str(inactive.pk) not in beneficiary_choices


@pytest.mark.django_db
def test_customer_profile_is_editable_and_does_not_allow_customer_to_set_kyc(client, customer):
    client.force_login(customer)

    response = client.get(reverse("customer-profile"))

    assert response.status_code == 200
    assert b"not assessed" in response.content
    profile = Customer.objects.get(user=customer)
    assert profile.customer_number.startswith("SYN")
    assert profile.kyc_status == Customer.KycStatus.NOT_PROVIDED

    response = client.post(reverse("customer-profile"), {
        "first_name": "Ananya",
        "last_name": "Rao",
        "email": "ananya@example.in",
        "phone_number": "9876543210",
        "date_of_birth": "1995-04-12",
        "address": "Pune, Maharashtra",
        "kyc_status": Customer.KycStatus.VERIFIED,
        "risk_level": Customer.RiskLevel.LOW,
    })

    assert response.status_code == 302
    profile.refresh_from_db()
    customer.refresh_from_db()
    assert profile.full_name == "Ananya Rao"
    assert profile.phone_number == "+91 9876543210"
    assert profile.profile_complete
    assert profile.kyc_status == Customer.KycStatus.NOT_PROVIDED
    assert profile.risk_level == Customer.RiskLevel.UNKNOWN
    assert customer.first_name == "Ananya"
    assert customer.email == "ananya@example.in"


@pytest.mark.django_db
def test_header_uses_customer_profile_name(client, customer):
    Customer.objects.create(user=customer, first_name="Sharvari", last_name="Kshirsagar")
    client.force_login(customer)

    response = client.get(reverse("dashboard"))

    assert b'<span class="avatar">S</span>' in response.content
    assert b'<span class="nav-username">Sharvari Kshirsagar</span>' in response.content
    assert b"alice</span>" not in response.content


@pytest.mark.django_db
def test_sign_out_returns_to_login_page(client, customer):
    client.force_login(customer)

    response = client.post(reverse("logout"))

    assert response.status_code == 302
    assert response.url == reverse("login")
    response = client.get(response.url)
    assert response.status_code == 200
    assert b"Welcome back" in response.content
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_customer_profile_rejects_invalid_indian_mobile(client, customer):
    client.force_login(customer)

    response = client.post(reverse("customer-profile"), {
        "first_name": "Ananya",
        "last_name": "Rao",
        "email": "ananya@example.in",
        "phone_number": "12345",
        "date_of_birth": "1995-04-12",
        "address": "Pune, Maharashtra",
    })

    assert response.status_code == 200
    assert b"valid 10-digit Indian mobile number" in response.content
    assert Customer.objects.get(user=customer).phone_number == ""


@pytest.mark.django_db
def test_form_offers_project_wide_and_own_beneficiaries(client, customer, other_customer, old_beneficiary):
    shared = Beneficiary.objects.create(owner=None, name="Shared Utility", destination_ref="SHARED")
    foreign = Beneficiary.objects.create(owner=other_customer, name="Private Utility", destination_ref="PRIVATE")
    client.force_login(customer)
    response = client.get(reverse("payments:new"))
    field = response.context["form"].fields["beneficiary"]
    choices = [str(value) for value, _ in field.choices if value]
    labels = {str(value): label for value, label in field.choices}
    assert str(old_beneficiary.pk) in choices
    assert str(shared.pk) in choices
    assert str(foreign.pk) not in choices
    assert labels[str(shared.pk)] == "Shared Utility (Project-wide)"
    assert b"Project-wide beneficiaries are shared across customers" in response.content


@pytest.mark.django_db
def test_authenticated_layout_uses_responsive_workspace_navigation(client, customer, account):
    client.force_login(customer)

    response = client.get(reverse("dashboard"))

    assert response.status_code == 200
    assert b'class="workspace-nav" aria-label="Main navigation"' in response.content
    assert b'href="/payments/new/"' in response.content
    assert b'href="/payments/fraud/"' not in response.content
    assert b"Balances across your linked accounts" in response.content
    assert b"Balances from your demo accounts" not in response.content
    assert b"Account on file" in response.content
    assert b"Card valid thru" not in response.content
    assert account.debit_card_expiry_date is None


@pytest.mark.django_db
def test_post_payment_end_to_end(client, customer, account, old_beneficiary):
    client.force_login(customer)
    form_page = client.get(reverse("payments:new"))
    key = form_page.context["form"].initial["idempotency_key"]
    response = client.post(reverse("payments:new"), {
        "source_account": account.pk,
        "beneficiary": old_beneficiary.pk,
        "amount": "750.00",
        "merchant_code": "SIM-GROCERY",
        "idempotency_key": key,
    })
    assert response.status_code == 302
    assert response["Location"] == reverse("payments:review")
    assert Payment.objects.count() == 0
    assert balance(account) == Decimal("250000.00")

    review = client.get(reverse("payments:review"))
    assert review.status_code == 200
    assert b"Review your payment" in review.content
    assert "••••ST-1".encode() in review.content
    assert b"Utility Co" in review.content
    assert b"Available balance" in review.content
    assert b"Total debit if approved" in review.content
    assert b"R-01" not in review.content
    assert b"Not evaluated" not in review.content
    response = client.post(reverse("payments:review"), {"confirm": "yes"})
    assert response.status_code == 302
    payment = Payment.objects.get()
    assert response["Location"] == reverse("payments:detail", kwargs={"public_ref": payment.public_ref})
    assert balance(account) == Decimal("249250.00")


@pytest.mark.django_db
def test_manual_bank_details_are_validated_masked_and_not_processed(client, customer, account):
    client.force_login(customer)
    account_number = "012345678901"
    data = {
        "source_account": account.pk,
        "recipient_method": "manual",
        "account_holder_name": "Asha Demo",
        "bank_name": "Example Bank",
        "account_number": account_number,
        "confirm_account_number": account_number,
        "ifsc_code": "abcd0123456",
        "account_type": "",
        "amount": "100.00",
        "merchant_code": "SIM-GROCERY",
        "idempotency_key": "manual-bank-entry",
    }
    response = client.post(reverse("payments:new"), data)

    assert response.status_code == 200
    assert b"Bank transfers are not supported." in response.content
    assert b"Example Bank" in response.content
    assert b"ABCD0123456" in response.content
    assert b"Not specified" in response.content
    assert "••••".encode() in response.content
    assert account_number.encode() not in response.content
    assert b"Confirm account number" not in response.content
    assert response["Cache-Control"].find("no-store") >= 0
    assert account.balance == Decimal("250000.00")
    assert Payment.objects.count() == 0
    assert Transaction.objects.count() == 0
    assert customer.beneficiaries.count() == 0
    assert account_number not in str(dict(client.session))

    response = client.post(reverse("payments:review"), {
        "manual_bank_confirmation": "yes",
        "manual_review_token": response.context["manual_review_token"],
    })
    assert response.status_code == 302
    assert Payment.objects.count() == 0
    assert account.balance == Decimal("250000.00")
    response = client.get(response.url)
    assert b"No payment was created and no funds were moved." in response.content
    assert account_number.encode() not in response.content


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("field", "value", "error_field"),
    [
        ("account_holder_name", "", "account_holder_name"),
        ("bank_name", "", "bank_name"),
        ("account_number", "1234", "account_number"),
        ("account_number", "12345ABC89", "account_number"),
        ("confirm_account_number", "123456789012", "confirm_account_number"),
        ("ifsc_code", "NOT-AN-IFSC", "ifsc_code"),
    ],
)
def test_manual_bank_details_reject_invalid_values_without_echoing_account(
    client, customer, account, field, value, error_field
):
    client.force_login(customer)
    account_number = "012345678901"
    data = {
        "source_account": account.pk,
        "recipient_method": "manual",
        "account_holder_name": "Asha Demo",
        "bank_name": "Example Bank",
        "account_number": account_number,
        "confirm_account_number": account_number,
        "ifsc_code": "ABCD0123456",
        "amount": "100.00",
        "merchant_code": "SIM-GROCERY",
        "idempotency_key": "invalid-manual-bank-entry",
    }
    data[field] = value
    response = client.post(reverse("payments:new"), data)

    assert response.status_code == 200
    assert response.context["form"].errors[error_field]
    assert account_number.encode() not in response.content
    assert account_number not in str(dict(client.session))
    assert Payment.objects.count() == 0
    assert customer.beneficiaries.count() == 0


@pytest.mark.django_db
def test_duplicate_manual_bank_confirmation_is_rejected(client, customer, account):
    client.force_login(customer)
    account_number = "111222333444"
    response = client.post(reverse("payments:new"), {
        "source_account": account.pk,
        "recipient_method": "manual",
        "account_holder_name": "Asha Demo",
        "bank_name": "Example Bank",
        "account_number": account_number,
        "confirm_account_number": account_number,
        "ifsc_code": "ABCD0123456",
        "amount": "100.00",
        "merchant_code": "SIM-GROCERY",
        "idempotency_key": "duplicate-manual-bank-entry",
    })
    token = response.context["manual_review_token"]
    confirmation = {
        "manual_bank_confirmation": "yes",
        "manual_review_token": token,
    }
    client.post(reverse("payments:review"), confirmation)
    response = client.post(reverse("payments:review"), confirmation)
    assert response.status_code == 302
    assert Payment.objects.count() == 0
    assert account.balance == Decimal("250000.00")
    response = client.get(response.url)
    assert b"review has expired" in response.content


@pytest.mark.django_db
def test_payment_amount_uses_text_input_and_keeps_server_validation(client, customer):
    client.force_login(customer)
    response = client.get(reverse("payments:new"))
    amount = response.context["form"].fields["amount"]
    assert amount.widget.input_type == "text"
    assert amount.widget.attrs["inputmode"] == "decimal"
    assert b'type="text" name="amount"' in response.content
    assert b'type="number" name="amount"' not in response.content

    for invalid_amount in ("-1.00", "1.234", "0.00"):
        response = client.post(reverse("payments:new"), {
            "source_account": "",
            "recipient_method": "saved",
            "amount": invalid_amount,
            "merchant_code": "SIM-GROCERY",
            "idempotency_key": f"invalid-amount-{invalid_amount}",
        })
        assert response.status_code == 200
        assert response.context["form"].errors["amount"]
    assert Payment.objects.count() == 0


@pytest.mark.django_db
def test_payment_review_previews_nonzero_score_and_receipt_records_it(
    client, customer, account
):
    client.force_login(customer)
    fresh_beneficiary = Beneficiary.objects.create(
        owner=customer,
        name="New Payee",
        destination_ref="T-NEW",
        created_at=timezone.now() - timedelta(hours=2),
    )
    client.post(reverse("payments:new"), {
        "source_account": account.pk,
        "beneficiary": fresh_beneficiary.pk,
        "amount": "500.00",
        "merchant_code": "SIM-GROCERY",
        "idempotency_key": "review-score-preview",
    })

    review = client.get(reverse("payments:review"))
    assert review.status_code == 200
    assert b"500.00" in review.content
    assert b"New Payee" in review.content
    assert b"Total debit if approved" in review.content
    assert Payment.objects.count() == 0

    response = client.post(reverse("payments:review"), {"confirm": "yes"})
    payment = Payment.objects.get()
    receipt = client.get(response["Location"])
    transaction_record = Transaction.objects.get(payment=payment)
    assert payment.fraud_score == 15
    assert transaction_record.risk_score == payment.fraud_score
    assert b"15 <small>/ 100 risk score</small>" in receipt.content
    assert b"Risk category" in receipt.content
    assert b"LOW" in receipt.content

    dashboard = client.get(reverse("dashboard"))
    history = client.get(reverse("transaction-history"))
    payment_list = client.get(reverse("payments:list"))
    api = client.get(reverse("recent-transactions-api"))
    assert b"15/100" in dashboard.content
    assert b"<strong>15</strong>/100" in history.content
    assert b"Risk: 15/100" in payment_list.content
    assert api.json()["results"][0]["fraud_score"] == 15
    assert api.json()["results"][0]["risk_category"] == "LOW"


@pytest.mark.django_db
def test_payment_review_renders_insufficient_funds_error_without_crashing(
    client, customer, account, old_beneficiary
):
    client.force_login(customer)
    client.post(reverse("payments:new"), {
        "source_account": account.pk,
        "beneficiary": old_beneficiary.pk,
        "amount": "300000.00",
        "merchant_code": "SIM-GROCERY",
        "idempotency_key": "insufficient-review",
    })

    response = client.post(reverse("payments:review"), {"confirm": "yes"})

    assert response.status_code == 200
    assert b"Insufficient balance for this payment." in response.content
    assert b"300000.00" in response.content
    assert b"Review your payment" in response.content
    assert Payment.objects.count() == 0
    assert balance(account) == Decimal("250000.00")


@pytest.mark.django_db
def test_payment_review_can_be_cancelled_without_creating_a_payment(client, customer, account, old_beneficiary):
    client.force_login(customer)
    client.post(reverse("payments:new"), {
        "source_account": account.pk,
        "beneficiary": old_beneficiary.pk,
        "amount": "750.00",
        "merchant_code": "SIM-GROCERY",
        "idempotency_key": "cancel-this-payment",
    })

    response = client.post(reverse("payments:review"), {"cancel": "yes"})

    assert response.status_code == 302
    assert Payment.objects.count() == 0
    assert balance(account) == Decimal("250000.00")
    assert "payment_review" not in client.session


@pytest.mark.django_db
def test_double_submit_of_same_form_debits_once(client, customer, account, old_beneficiary):
    client.force_login(customer)
    data = {
        "source_account": account.pk, "beneficiary": old_beneficiary.pk,
        "amount": "750.00", "merchant_code": "SIM-GROCERY",
        "idempotency_key": "same-form-key",
    }
    client.post(reverse("payments:new"), data)
    client.post(reverse("payments:new"), data)
    client.post(reverse("payments:review"), {"confirm": "yes"})
    client.post(reverse("payments:review"), {"confirm": "yes"})
    assert Payment.objects.count() == 1
    assert balance(account) == Decimal("249250.00")


@pytest.mark.django_db
def test_detail_page_shows_risk_and_ledger(client, customer, account, old_beneficiary):
    p = pay(customer, account, old_beneficiary)
    client.force_login(customer)
    response = client.get(reverse("payments:detail", kwargs={"public_ref": p.public_ref}))
    assert response.status_code == 200
    assert b"Risk assessment" in response.content
    assert b'aria-valuenow="0"' in response.content
    assert b"0 <small>/ 100 risk score</small>" in response.content
    assert b"Fraud rules and reasons" not in response.content
    assert b"R-01" not in response.content
    assert b"Not evaluated" not in response.content
    assert b"Processing timeline" not in response.content
    assert b"-500.00" in response.content


@pytest.mark.django_db
def test_detail_preserves_triggered_labels_for_legacy_rule_records(
    client, customer, account, old_beneficiary
):
    payment = pay(customer, account, old_beneficiary)
    payment.fraud_reasons = [{
        "rule_id": "R-01",
        "points": 30,
        "explanation": "Legacy stored triggered rule.",
    }]
    payment.save(update_fields=["fraud_reasons"])
    client.force_login(customer)

    response = client.get(reverse("payments:detail", kwargs={"public_ref": payment.public_ref}))

    assert response.status_code == 200
    assert b"Risk assessment" in response.content
    assert b"R-01" not in response.content
    assert b"Legacy record:" not in response.content


@pytest.mark.django_db
def test_statement_csv_is_customer_scoped_and_uses_ledger_debits(client, customer, other_customer, account, old_beneficiary):
    pay(customer, account, old_beneficiary)
    other_account = BankAccount.objects.create(
        owner=other_customer, account_ref="T-OTHER", balance=Decimal("1000.00"),
        ledger_balance=Decimal("1000.00"),
    )
    pay(other_customer, other_account, merchant="SIM-ERROR")

    client.force_login(customer)
    response = client.get(reverse("payments:statement-csv"))

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")
    assert b"500.00" in response.content
    assert b"-500.00" not in response.content
    assert b"T-OTHER" not in response.content
    assert b"SIM-GROCERY" in response.content


@pytest.mark.django_db
def test_internal_transfer_statement_reports_only_the_sender_debit(
    client, customer, other_customer, account
):
    branch = BankBranch.objects.get(branch_code="00001")
    destination = BankAccount.objects.create(
        owner=other_customer,
        account_ref="100000000026",
        branch=branch,
        balance=Decimal("1000.00"),
    )
    beneficiary = create_internal_beneficiary(customer, destination)
    pay(customer, account, beneficiary, amount="25.00", key="statement-internal")
    client.force_login(customer)

    response = client.get(reverse("payments:statement-csv"))

    assert response.status_code == 200
    columns = response.content.decode().splitlines()[1].split(",")
    assert columns[5] == "25.00"
    assert Decimal(columns[6]) == Decimal("25.00")


@pytest.mark.django_db
def test_dashboard_uses_customer_payment_data_and_masks_account_reference(
    client, customer, other_customer, account, old_beneficiary
):
    pay(customer, account, old_beneficiary, now=timezone.now())
    other_account = BankAccount.objects.create(
        owner=other_customer, account_ref="T-OTHER", balance=Decimal("1000.00"),
        ledger_balance=Decimal("1000.00"),
    )
    pay(other_customer, other_account, merchant="SIM-GROCERY", key="other-payment", now=timezone.now())
    client.force_login(customer)

    response = client.get(reverse("dashboard"))

    assert response.status_code == 200
    assert response.context["successful_count"] == 1
    assert response.context["monthly_spend"] == Decimal("500.00")
    assert len(response.context["monthly_activity"]) == 6
    assert b"**** 0001" in response.content
    assert b"T-OTHER" not in response.content


@pytest.mark.django_db
def test_fraud_console_requires_analyst_role_and_audits_case_updates(
    client, customer, account, old_beneficiary
):
    payment = pay(customer, account, old_beneficiary, amount="150000.00")
    case = payment.fraud_case
    client.force_login(customer)
    assert client.get(reverse("payments:fraud-center")).status_code == 403
    assert client.get(reverse("payments:fraud-case", kwargs={"case_id": case.pk})).status_code == 403

    analyst_group, _ = Group.objects.get_or_create(name="Fraud Analysts")
    customer.groups.add(analyst_group)
    response = client.get(reverse("payments:fraud-center"))
    assert response.status_code == 200
    assert b"Fraud intelligence" in response.content
    case_detail = client.get(
        reverse("payments:fraud-case", kwargs={"case_id": case.pk})
    )
    assert case_detail.status_code == 200
    assert b"Rule-by-rule analysis" not in case_detail.content
    assert b"R-01" not in case_detail.content

    response = client.post(
        reverse("payments:fraud-case", kwargs={"case_id": case.pk}),
        {"status": "INVESTIGATING", "analyst_note": "Reviewing the triggered amount rule."},
    )
    assert response.status_code == 302
    case.refresh_from_db()
    assert case.status == "INVESTIGATING"
    assert case.assigned_reviewer == customer
    event = AuditEvent.objects.get(
        object_type="FraudCase", object_id=str(case.pk), action="FRAUD_CASE_UPDATED"
    )
    assert event.metadata["from_status"] == "NEW"
    assert event.metadata["to_status"] == "INVESTIGATING"
    assert event.metadata["note"] == "Reviewing the triggered amount rule."


@pytest.mark.django_db
def test_customer_transaction_filters_are_applied_server_side(client, customer, account, old_beneficiary):
    pay(customer, account, old_beneficiary, amount="500.00", key="small")
    pay(customer, account, old_beneficiary, amount="750.00", key="large")
    client.force_login(customer)

    response = client.get(reverse("payments:list"), {"amount_min": "700.00", "status": "SUCCEEDED"})

    assert response.status_code == 200
    assert response.context["page_obj"].paginator.count == 1
    assert response.context["page_obj"][0].amount == Decimal("750.00")
