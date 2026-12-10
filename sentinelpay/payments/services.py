"""
Payment orchestration. Views call create_payment and contain no business logic.

Idempotency: (customer, idempotency_key) is unique in the database. A repeat
with the same fingerprint returns the original payment. A repeat with a
different fingerprint raises IdempotencyConflict.

Money: external simulator payments post a debit only on SUCCESS. Approved
internal transfers post a paired debit and credit atomically. TIMEOUT leaves an
external payment UNKNOWN with no debit, and the system never retries it
automatically.
"""
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
from time import perf_counter_ns

from django.db import IntegrityError, transaction
from django.db.models import Avg, F, Q
from django.utils import timezone

from audit.services import record_event
from banking.models import BankAccount, Beneficiary, Transaction
from banking.services import MAX_ACCOUNT_BALANCE
from fraud_engine.engine import PaymentContext, evaluate

from .gateway import (
    SIMULATED_BANK_TRANSFER_CODE,
    SIMULATOR_MERCHANTS,
    GatewayOutcome,
    SimulatedGateway,
)
from .models import FraudCase, LedgerEntry, Payment
from .states import Status, transition

class PaymentError(Exception):
    pass


class InsufficientFunds(PaymentError):
    pass


class IdempotencyConflict(PaymentError):
    pass


def _fingerprint(customer_id, account_id, beneficiary_id, amount, merchant_code):
    canonical = json.dumps(
        {
            "customer": customer_id,
            "account": account_id,
            "beneficiary": beneficiary_id,
            "amount": f"{amount:.2f}",
            "merchant": merchant_code,
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _replay_or_conflict(customer, idempotency_key, fingerprint):
    existing = Payment.objects.filter(customer=customer, idempotency_key=idempotency_key).first()
    if existing is None:
        return None
    if existing.request_fingerprint != fingerprint:
        raise IdempotencyConflict("This idempotency key was already used for a different payment.")
    return existing


def _build_context(customer, account, beneficiary, amount, now) -> PaymentContext:
    window_start = now - timedelta(days=30)
    avg = (
        Payment.objects.filter(source_account=account, status=Status.SUCCEEDED, created_at__gte=window_start)
        .aggregate(avg=Avg("amount"))["avg"]
    )
    recent = Payment.objects.filter(customer=customer, created_at__gte=now - timedelta(hours=1))
    local_time = timezone.localtime(now)
    return PaymentContext(
        amount=amount,
        source_account_avg_amount_30d=Decimal(str(avg or "0")),
        payments_last_hour=recent.count(),
        failed_attempts_last_hour=recent.filter(status__in=[Status.FAILED, Status.REJECTED]).count(),
        beneficiary_added_at=beneficiary.created_at if beneficiary else None,
        payment_time=local_time,
        is_new_device=None,
        ip_country=None,
        home_country=None,
    )


def evaluate_payment_risk(*, customer, account, beneficiary, amount, now=None):
    """Evaluate the same risk context used during payment processing."""
    now = now or timezone.now()
    return evaluate(_build_context(customer, account, beneficiary, amount, now))


def _post_debit(payment: Payment) -> bool:
    updated = BankAccount.objects.filter(
        pk=payment.source_account_id,
        balance__gte=payment.amount,
        ledger_balance__gte=payment.amount,
    ).update(
        balance=F("balance") - payment.amount,
        ledger_balance=F("ledger_balance") - payment.amount,
    )
    if updated != 1:
        return False
    LedgerEntry.objects.create(account_id=payment.source_account_id, payment=payment, amount=-payment.amount)
    return True


def _post_internal_transfer(payment: Payment, destination: BankAccount) -> bool:
    source = payment.source_account
    amount = payment.amount
    if (
        destination.balance + amount > MAX_ACCOUNT_BALANCE
        or destination.ledger_balance + amount > MAX_ACCOUNT_BALANCE
    ):
        return False

    debited = BankAccount.objects.filter(
        pk=source.pk,
        balance__gte=amount,
        ledger_balance__gte=amount,
    ).update(
        balance=F("balance") - amount,
        ledger_balance=F("ledger_balance") - amount,
    )
    if debited != 1:
        return False

    credited = BankAccount.objects.filter(
        pk=destination.pk,
        account_status=BankAccount.AccountStatus.ACTIVE,
        balance__lte=MAX_ACCOUNT_BALANCE - amount,
        ledger_balance__lte=MAX_ACCOUNT_BALANCE - amount,
    ).update(
        balance=F("balance") + amount,
        ledger_balance=F("ledger_balance") + amount,
    )
    if credited != 1:
        raise PaymentError("Recipient account changed while the transfer was processing.")

    LedgerEntry.objects.create(
        account=source, payment=payment, amount=-amount
    )
    LedgerEntry.objects.create(
        account=destination, payment=payment, amount=amount
    )
    return True


def _record_internal_receipt(payment, destination, processed_at, processing_time_ms):
    source = payment.source_account
    transaction_record = Transaction.objects.create(
        account=destination,
        transaction_type=Transaction.Type.TRANSFER,
        description=f"Received from {source.account_holder_name[:90]} · {payment.public_ref}",
        amount=payment.amount,
        currency=payment.currency,
        transaction_status=Transaction.Status.SUCCEEDED,
        risk_score=payment.fraud_score,
        created_at=payment.created_at,
        processed_at=processed_at,
        processing_time_ms=processing_time_ms,
    )
    record_event(
        actor=payment.customer,
        action="TRANSACTION_CREATED",
        object_type="Transaction",
        object_id=transaction_record.pk,
        correlation_id=payment.public_ref,
        metadata={
            "transaction_type": transaction_record.transaction_type,
            "direction": "CREDIT",
            "payment_reference": str(payment.public_ref),
        },
    )


def _record_stage(payment, customer, action, label):
    record_event(
        actor=customer,
        action=action,
        object_type="Payment",
        object_id=payment.pk,
        correlation_id=payment.public_ref,
        metadata={"stage": label},
    )


def _transition_payment(payment, transaction_record, new_status, customer):
    previous_status = payment.status
    transition(payment, new_status)
    transaction_record.transaction_status = payment.status
    transaction_record.save(update_fields=["transaction_status"])
    record_event(
        actor=customer,
        action="TRANSACTION_STATUS_CHANGED",
        object_type="Transaction",
        object_id=transaction_record.pk,
        correlation_id=payment.public_ref,
        metadata={"from_status": previous_status, "to_status": payment.status},
    )


def _process(
    *,
    customer,
    account_id,
    beneficiary_id,
    amount,
    merchant_code,
    idempotency_key,
    fingerprint,
    now,
    started_at_ns,
):
    beneficiary = None
    if beneficiary_id is not None:
        beneficiary = Beneficiary.objects.select_for_update().filter(pk=beneficiary_id).filter(
            Q(owner=customer) | Q(owner__isnull=True)
        ).filter(is_active=True).first()
        if beneficiary is None:
            raise PaymentError("Beneficiary was not found.")

    destination_account_id = (
        beneficiary.destination_account_id
        if beneficiary
        and beneficiary.beneficiary_type == Beneficiary.BeneficiaryType.INTERNAL
        else None
    )
    account_ids = [account_id]
    if destination_account_id is not None:
        account_ids.append(destination_account_id)
    locked_accounts = {
        item.pk: item
        for item in BankAccount.objects.select_for_update()
        .filter(pk__in=account_ids)
        .order_by("pk")
    }
    account = locked_accounts.get(account_id)
    if account is None or account.owner_id != customer.pk:
        raise PaymentError("Source account was not found.")
    if account.account_status != BankAccount.AccountStatus.ACTIVE:
        raise PaymentError("Payments can only be made from an active account.")

    destination_account = None
    is_internal_transfer = bool(
        beneficiary
        and beneficiary.beneficiary_type == Beneficiary.BeneficiaryType.INTERNAL
    )
    if is_internal_transfer:
        destination_account = locked_accounts.get(destination_account_id)
        if (
            beneficiary.owner_id != customer.pk
            or destination_account is None
            or destination_account.owner_id == customer.pk
            or destination_account.account_status != BankAccount.AccountStatus.ACTIVE
        ):
            raise PaymentError("The SentinelPay recipient account is not available.")
        if destination_account.currency != account.currency:
            raise PaymentError("Sender and recipient accounts must use the same currency.")

    if merchant_code == SIMULATED_BANK_TRANSFER_CODE and not (
        beneficiary and beneficiary.has_bank_account
    ):
        raise PaymentError("Select a saved bank beneficiary for a demo transfer.")
    if amount > account.balance:
        raise InsufficientFunds("Insufficient balance for this payment.")

    evaluation = evaluate_payment_risk(
        customer=customer, account=account, beneficiary=beneficiary, amount=amount, now=now
    )

    payment = Payment.objects.create(
        customer=customer,
        source_account=account,
        beneficiary=beneficiary,
        amount=amount,
        currency=account.currency,
        merchant_code=merchant_code,
        idempotency_key=idempotency_key,
        request_fingerprint=fingerprint,
        fraud_score=evaluation.score,
        fraud_decision=evaluation.decision,
        fraud_ruleset_version=evaluation.ruleset_version,
        fraud_reasons=[
            {
                "rule_id": r.rule_id,
                "triggered": r.triggered,
                "evaluated": r.evaluated,
                "points": r.points,
                "explanation": r.explanation,
            }
            for r in evaluation.results
        ],
        created_at=now,
    )
    transaction_record = Transaction.objects.create(
        payment=payment,
        account=account,
        beneficiary=beneficiary,
        transaction_type=(
            Transaction.Type.TRANSFER if beneficiary else Transaction.Type.PAYMENT
        ),
        description=beneficiary.name if beneficiary else merchant_code,
        amount=payment.amount,
        currency=payment.currency,
        transaction_status=payment.status,
        risk_score=evaluation.score,
        created_at=payment.created_at,
    )
    record_event(
        actor=customer,
        action="TRANSACTION_CREATED",
        object_type="Transaction",
        object_id=transaction_record.pk,
        correlation_id=payment.public_ref,
        metadata={"transaction_type": transaction_record.transaction_type},
    )
    _record_stage(payment, customer, "REQUEST_VALIDATED", "Request validated")
    _record_stage(payment, customer, "AUTHORIZATION_VERIFIED", "Account and beneficiary ownership verified")
    _record_stage(payment, customer, "BALANCE_CHECKED", "Available balance checked")
    _record_stage(payment, customer, "IDEMPOTENCY_CHECKED", "Idempotency key accepted")
    _record_stage(payment, customer, "PAYMENT_INITIATED", "Payment initiated")
    record_event(
        actor=customer, action="FRAUD_EVALUATED", object_type="Payment", object_id=payment.pk,
        correlation_id=payment.public_ref,
        metadata={"score": evaluation.score, "decision": evaluation.decision,
                  "ruleset": evaluation.ruleset_version},
    )
    record_event(
        actor=customer,
        action="FRAUD_DECISION_RECORDED",
        object_type="Transaction",
        object_id=transaction_record.pk,
        correlation_id=payment.public_ref,
        metadata={
            "score": evaluation.score,
            "decision": evaluation.decision,
            "ruleset": evaluation.ruleset_version,
        },
    )

    if evaluation.decision == "DECLINE":
        _transition_payment(payment, transaction_record, Status.REJECTED, customer)
    elif evaluation.decision in ("REVIEW", "STEP_UP"):
        # The step-up challenge flow is not built in this slice, so the payment is held without a debit.
        _transition_payment(payment, transaction_record, Status.HELD_FOR_REVIEW, customer)
    else:
        _transition_payment(payment, transaction_record, Status.SUBMITTED, customer)
        if is_internal_transfer:
            _record_stage(payment, customer, "PAYMENT_SUBMITTED", "Internal SentinelPay transfer initiated")
            if _post_internal_transfer(payment, destination_account):
                payment.gateway_code = "INTERNAL_TRANSFER"
                payment.save(update_fields=["gateway_code", "updated_at"])
                _transition_payment(payment, transaction_record, Status.SUCCEEDED, customer)
            else:
                payment.gateway_code = "INTERNAL_POST_REJECTED"
                payment.save(update_fields=["gateway_code", "updated_at"])
                _transition_payment(payment, transaction_record, Status.FAILED, customer)
        else:
            _record_stage(payment, customer, "PAYMENT_SUBMITTED", "Submitted to payment simulator")
            response = SimulatedGateway().submit(merchant_code, amount, reference=str(payment.public_ref))
            payment.gateway_code = response.code
            payment.save(update_fields=["gateway_code", "updated_at"])
            if response.outcome is GatewayOutcome.SUCCESS:
                if _post_debit(payment):
                    _transition_payment(payment, transaction_record, Status.SUCCEEDED, customer)
                else:
                    # Simulator said success but the balance check failed at posting. Flagged for reconciliation.
                    payment.gateway_code = "SIM_POST_REJECTED"
                    payment.save(update_fields=["gateway_code", "updated_at"])
                    _transition_payment(payment, transaction_record, Status.FAILED, customer)
            elif response.outcome is GatewayOutcome.TIMEOUT:
                _transition_payment(payment, transaction_record, Status.UNKNOWN, customer)
            else:
                _transition_payment(payment, transaction_record, Status.FAILED, customer)

    if payment.status in (Status.HELD_FOR_REVIEW, Status.REJECTED):
        severity = (
            FraudCase.Severity.CRITICAL if evaluation.score >= 80
            else FraudCase.Severity.HIGH if evaluation.score >= 60
            else FraudCase.Severity.MEDIUM
        )
        case = FraudCase.objects.create(payment=payment, severity=severity)
        record_event(
            actor=None,
            action="FRAUD_CASE_CREATED",
            object_type="FraudCase",
            object_id=case.pk,
            correlation_id=payment.public_ref,
            metadata={"severity": severity, "payment_ref": str(payment.public_ref)},
        )

    processed_at = timezone.now()
    transaction_record.processed_at = processed_at
    transaction_record.processing_time_ms = max(
        0, (perf_counter_ns() - started_at_ns) // 1_000_000
    )
    transaction_record.save(
        update_fields=["processed_at", "processing_time_ms"]
    )
    if is_internal_transfer and payment.status == Status.SUCCEEDED:
        _record_internal_receipt(
            payment,
            destination_account,
            processed_at,
            transaction_record.processing_time_ms,
        )
    record_event(
        actor=customer,
        action="TRANSACTION_PROCESSING_COMPLETED",
        object_type="Transaction",
        object_id=transaction_record.pk,
        correlation_id=payment.public_ref,
        metadata={
            "status": transaction_record.transaction_status,
            "processing_time_ms": transaction_record.processing_time_ms,
        },
    )
    record_event(
        actor=customer, action=f"PAYMENT_{payment.status}", object_type="Payment", object_id=payment.pk,
        correlation_id=payment.public_ref,
        metadata={
            "gateway_code": payment.gateway_code,
            "stage": f"Payment {payment.get_status_display().lower()}",
            "transaction_reference": str(transaction_record.transaction_reference),
        },
    )
    return payment


def create_payment(*, customer, account_id, beneficiary_id, amount, merchant_code, idempotency_key, now=None) -> Payment:
    """now is injectable so that time-based rules are deterministic in tests and demos."""
    now = now or timezone.now()
    if amount <= 0:
        raise PaymentError("Amount must be positive.")
    if beneficiary_id is not None:
        beneficiary = Beneficiary.objects.filter(
            pk=beneficiary_id,
            is_active=True,
        ).filter(Q(owner=customer) | Q(owner__isnull=True)).first()
        if (
            beneficiary
            and beneficiary.beneficiary_type == Beneficiary.BeneficiaryType.INTERNAL
        ):
            merchant_code = SIMULATED_BANK_TRANSFER_CODE
    if merchant_code not in SIMULATOR_MERCHANTS:
        raise PaymentError("Unknown merchant.")

    fingerprint = _fingerprint(customer.pk, account_id, beneficiary_id, amount, merchant_code)
    existing = _replay_or_conflict(customer, idempotency_key, fingerprint)
    if existing is not None:
        return existing

    try:
        started_at_ns = perf_counter_ns()
        with transaction.atomic():
            return _process(
                customer=customer, account_id=account_id, beneficiary_id=beneficiary_id,
                amount=amount, merchant_code=merchant_code,
                idempotency_key=idempotency_key, fingerprint=fingerprint, now=now,
                started_at_ns=started_at_ns,
            )
    except IntegrityError:
        # A concurrent request with the same key won the race. Return its result or report a conflict.
        existing = _replay_or_conflict(customer, idempotency_key, fingerprint)
        if existing is not None:
            return existing
        raise
