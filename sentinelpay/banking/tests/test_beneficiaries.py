import re
from decimal import Decimal

import pytest
from cryptography.fernet import Fernet
from django.test import Client
from django.urls import reverse

from banking.models import BankAccount, BankBranch, Beneficiary, Customer, Transaction
from banking.security import (
    account_number_fingerprint,
    decrypt_account_number,
    encrypt_account_number,
)
from payments.gateway import SIMULATED_BANK_TRANSFER_CODE
from payments.models import LedgerEntry, Payment
from payments.services import PaymentError, create_payment


@pytest.fixture(autouse=True)
def encryption_key(settings):
    settings.BANK_DETAILS_ENCRYPTION_KEY = Fernet.generate_key().decode("ascii")


def beneficiary_data(account_number="123456789012"):
    return {
        "name": "Asha Patel",
        "nickname": "Rent",
        "bank_name": "Example Bank",
        "bank_code": "ABCD0123456",
        "account_type": "SAVINGS",
        "account_number": account_number,
        "confirm_account_number": account_number,
    }


def create_saved_beneficiary(owner, account_number="123456789012"):
    return Beneficiary.objects.create(
        owner=owner,
        name="Asha Patel",
        nickname="Rent",
        bank_name="Example Bank",
        bank_code="ABCD0123456",
        account_type=Beneficiary.AccountType.SAVINGS,
        destination_ref="SYN-BEN-test",
        encrypted_account_number=encrypt_account_number(account_number),
        account_number_fingerprint=account_number_fingerprint(account_number),
        account_number_last4=account_number[-4:],
    )


@pytest.mark.django_db
def test_customer_can_add_encrypted_beneficiary_and_only_sees_masked_number(client, customer):
    client.force_login(customer)

    response = client.post(reverse("beneficiary-create"), beneficiary_data())

    assert response.status_code == 302
    beneficiary = Beneficiary.objects.get(owner=customer)
    assert beneficiary.destination_ref.startswith("SYN-BEN-")
    assert "123456789012" not in beneficiary.destination_ref
    assert beneficiary.encrypted_account_number != "123456789012"
    assert decrypt_account_number(beneficiary.encrypted_account_number) == "123456789012"
    assert beneficiary.account_number_last4 == "9012"
    assert beneficiary.masked_destination == "••••9012"
    assert beneficiary.verification_status == Beneficiary.VerificationStatus.NOT_VERIFIED

    response = client.get(reverse("beneficiary-list"))
    assert response.status_code == 200
    assert b"9012" in response.content
    assert b"123456789012" not in response.content


@pytest.mark.django_db
def test_beneficiary_form_accepts_its_current_csrf_token(customer):
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(customer)

    form_page = csrf_client.get(reverse("beneficiary-create"))
    assert form_page.status_code == 200
    token = re.search(
        rb'name="csrfmiddlewaretoken" value="([^"]+)"',
        form_page.content,
    )
    assert token is not None

    response = csrf_client.post(
        reverse("beneficiary-create"),
        {"csrfmiddlewaretoken": token.group(1).decode(), **beneficiary_data()},
    )

    assert response.status_code == 302
    assert Beneficiary.objects.filter(owner=customer).exists()


@pytest.mark.django_db
def test_customer_can_verify_and_save_another_internal_account(
    client, customer, other_customer
):
    branch = BankBranch.objects.get(branch_code="00001")
    Customer.objects.create(
        user=other_customer,
        first_name="Customer",
        last_name="B",
    )
    destination = BankAccount.objects.create(
        owner=other_customer,
        account_ref="100000000002",
        branch=branch,
        account_type=BankAccount.AccountType.SAVINGS,
    )
    client.force_login(customer)
    url = reverse("beneficiary-create")
    data = {
        "internal_account_number": destination.account_ref,
        "internal_ifsc_code": branch.ifsc_code,
        "internal_nickname": "Friend",
        "internal_action": "verify",
    }

    verified = client.post(url, data)
    assert verified.status_code == 200
    assert b"Account verified internally" in verified.content
    assert b"Customer B" in verified.content
    assert not Beneficiary.objects.filter(owner=customer).exists()

    data.update({"internal_action": "add", "confirm_internal": "yes"})
    saved = client.post(url, data)
    assert saved.status_code == 302
    beneficiary = Beneficiary.objects.get(owner=customer)
    assert beneficiary.beneficiary_type == Beneficiary.BeneficiaryType.INTERNAL
    assert beneficiary.destination_account == destination
    assert beneficiary.name == "Customer B"
    assert beneficiary.bank_code == "SENT0000001"
    assert beneficiary.verification_status == Beneficiary.VerificationStatus.VERIFIED


@pytest.mark.django_db
def test_internal_beneficiary_rejects_self_and_wrong_ifsc(
    client, customer, account
):
    branch = BankBranch.objects.get(branch_code="00001")
    account.branch = branch
    account.save(update_fields=["branch"])
    client.force_login(customer)

    self_response = client.post(
        reverse("beneficiary-create"),
        {
            "internal_action": "verify",
            "internal_account_number": account.account_ref,
            "internal_ifsc_code": branch.ifsc_code,
        },
    )
    wrong_ifsc_response = client.post(
        reverse("beneficiary-create"),
        {
            "internal_action": "verify",
            "internal_account_number": "100000000099",
            "internal_ifsc_code": branch.ifsc_code,
        },
    )

    assert b"cannot add your own account" in self_response.content
    assert b"could not verify" in wrong_ifsc_response.content


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("overrides", "expected_error"),
    [
        ({"bank_code": "NOT-AN-IFSC"}, "valid 11-character Indian IFSC"),
        ({"confirm_account_number": "123456789999"}, "account numbers do not match"),
        ({"account_number": "12345", "confirm_account_number": "12345"}, "9 to 18 digits"),
    ],
)
def test_beneficiary_form_rejects_invalid_details(
    client, customer, overrides, expected_error
):
    data = beneficiary_data()
    data.update(overrides)
    client.force_login(customer)

    response = client.post(reverse("beneficiary-create"), data)

    assert response.status_code == 200
    assert expected_error.lower().encode() in response.content.lower()
    assert not Beneficiary.objects.filter(owner=customer).exists()


@pytest.mark.django_db
def test_customer_cannot_add_duplicate_account_number(client, customer):
    create_saved_beneficiary(customer)
    client.force_login(customer)

    response = client.post(reverse("beneficiary-create"), beneficiary_data())

    assert response.status_code == 200
    assert b"already exists" in response.content
    assert Beneficiary.objects.filter(owner=customer, is_active=True).count() == 1


@pytest.mark.django_db
def test_beneficiary_edit_and_remove_are_owner_scoped_and_preserve_history(
    client, customer, other_customer, account
):
    beneficiary = create_saved_beneficiary(customer)
    other_beneficiary = create_saved_beneficiary(other_customer, "987654321098")
    transaction = Transaction.objects.create(
        account=account,
        beneficiary=beneficiary,
        transaction_type=Transaction.Type.TRANSFER,
        description="Historical transfer",
        amount=Decimal("10.00"),
        currency="INR",
        transaction_status=Transaction.Status.SUCCEEDED,
    )
    client.force_login(customer)

    foreign_edit = client.get(
        reverse("beneficiary-edit", kwargs={"beneficiary_id": other_beneficiary.pk})
    )
    foreign_remove = client.post(
        reverse("beneficiary-delete", kwargs={"beneficiary_id": other_beneficiary.pk})
    )
    assert foreign_edit.status_code == 404
    assert foreign_remove.status_code == 302
    other_beneficiary.refresh_from_db()
    assert other_beneficiary.is_active

    response = client.post(
        reverse("beneficiary-delete", kwargs={"beneficiary_id": beneficiary.pk})
    )
    assert response.status_code == 302
    beneficiary.refresh_from_db()
    assert not beneficiary.is_active
    assert beneficiary.account_number_fingerprint is None
    assert Transaction.objects.get(pk=transaction.pk).beneficiary_id == beneficiary.pk
    assert beneficiary.encrypted_account_number


@pytest.mark.django_db
def test_bank_beneficiary_returns_selected_and_uses_the_chosen_simulator_outcome(
    client, customer, account
):
    client.force_login(customer)
    data = beneficiary_data()
    data["next"] = "payment"

    response = client.post(reverse("beneficiary-create"), data)

    beneficiary = Beneficiary.objects.get(owner=customer)
    assert response.status_code == 302
    assert response.url == f"{reverse('payments:new')}?beneficiary={beneficiary.pk}"

    payment_form = client.get(response.url)
    assert payment_form.status_code == 200
    assert str(beneficiary.pk).encode() in payment_form.content
    assert b"9012" in payment_form.content
    assert SIMULATED_BANK_TRANSFER_CODE.encode() not in payment_form.content

    response = client.post(
        reverse("payments:new"),
        {
            "recipient_method": "saved",
            "source_account": account.pk,
            "beneficiary": beneficiary.pk,
            "amount": "25.00",
            "merchant_code": "SIM-DECLINE",
            "idempotency_key": "bank-beneficiary-review",
        },
    )
    assert response.status_code == 302
    assert response.url == reverse("payments:review")

    review = client.get(reverse("payments:review"))
    assert review.status_code == 200
    assert b"Bank transfers are not supported" not in review.content
    assert b"processed against your demo account" in review.content

    response = client.post(reverse("payments:review"), {"confirm": "yes"})
    assert response.status_code == 302
    payment = Payment.objects.get()
    assert payment.status == Payment.Status.FAILED
    assert payment.merchant_code == "SIM-DECLINE"
    assert payment.gateway_code == "SIM_DECLINED"
    assert payment.beneficiary_id == beneficiary.pk
    transaction = Transaction.objects.get(payment=payment)
    assert transaction.transaction_type == Transaction.Type.TRANSFER
    assert transaction.transaction_status == Transaction.Status.FAILED
    assert transaction.beneficiary_id == beneficiary.pk
    assert not LedgerEntry.objects.filter(payment=payment).exists()
    assert beneficiary.verification_status == Beneficiary.VerificationStatus.NOT_VERIFIED
    account.refresh_from_db()
    assert account.balance == Decimal("250000.00")
    assert account.ledger_balance == Decimal("250000.00")


@pytest.mark.django_db
def test_demo_bank_transfer_route_requires_a_saved_bank_beneficiary(customer, account):
    with pytest.raises(PaymentError, match="saved bank beneficiary"):
        create_payment(
            customer=customer,
            account_id=account.pk,
            beneficiary_id=None,
            amount=Decimal("25.00"),
            merchant_code=SIMULATED_BANK_TRANSFER_CODE,
            idempotency_key="bank-transfer-without-beneficiary",
        )

    assert Payment.objects.count() == 0
    assert Transaction.objects.count() == 0


@pytest.mark.django_db
def test_payment_service_honors_decline_for_unverified_bank_beneficiary(
    customer, account
):
    beneficiary = create_saved_beneficiary(customer)

    payment = create_payment(
        customer=customer,
        account_id=account.pk,
        beneficiary_id=beneficiary.pk,
        amount=Decimal("25.00"),
        merchant_code="SIM-DECLINE",
        idempotency_key="direct-bank-beneficiary",
    )

    assert payment.status == Payment.Status.FAILED
    assert payment.merchant_code == "SIM-DECLINE"
    assert payment.beneficiary_id == beneficiary.pk
    assert Transaction.objects.get(payment=payment).transaction_status == Transaction.Status.FAILED
    assert payment.gateway_code == "SIM_DECLINED"
    assert not LedgerEntry.objects.filter(payment=payment).exists()
    account.refresh_from_db()
    assert account.balance == Decimal("250000.00")
