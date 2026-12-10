import csv
import secrets
import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Avg, Count, F, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache

from audit.models import AuditEvent
from banking.models import Beneficiary, Transaction
from banking.permissions import user_can_review_fraud

from .forms import (
    FraudCaseUpdateForm,
    PaymentFilterForm,
    PaymentForm,
    TransactionMonitorFilterForm,
)
from .models import FraudCase, Payment
from .services import (
    IdempotencyConflict,
    InsufficientFunds,
    PaymentError,
    create_payment,
)

CASE_TRANSITIONS = {
    FraudCase.Status.NEW: {
        FraudCase.Status.INVESTIGATING, FraudCase.Status.ESCALATED,
        FraudCase.Status.RESOLVED, FraudCase.Status.FALSE_POSITIVE,
    },
    FraudCase.Status.INVESTIGATING: {
        FraudCase.Status.NEW, FraudCase.Status.ESCALATED,
        FraudCase.Status.RESOLVED, FraudCase.Status.FALSE_POSITIVE,
    },
    FraudCase.Status.ESCALATED: {
        FraudCase.Status.INVESTIGATING, FraudCase.Status.RESOLVED,
        FraudCase.Status.FALSE_POSITIVE,
    },
    FraudCase.Status.RESOLVED: set(),
    FraudCase.Status.FALSE_POSITIVE: set(),
}


def _require_fraud_access(user):
    if not user_can_review_fraud(user):
        raise PermissionDenied


def _payment_queryset():
    return Payment.objects.select_related(
        "customer", "source_account", "beneficiary"
    ).annotate(
        posted_debit=Sum(
            "ledger_entries__amount",
            filter=Q(ledger_entries__account_id=F("source_account_id")),
        )
    )


def _filtered_payments(request, queryset, form_class=PaymentFilterForm):
    form = form_class(request.GET)
    if form.is_valid():
        queryset = form.apply_to(queryset)
    return form, queryset


@login_required
@never_cache
def payment_create(request):
    if request.method == "POST":
        form = PaymentForm(request.POST, user=request.user)
        if form.is_valid():
            data = form.cleaned_data
            if data["recipient_method"] == "manual":
                request.session.pop("payment_review", None)
                review_token = uuid.uuid4().hex
                request.session["manual_payment_review"] = review_token
                return render(request, "payments/payment_review.html", {
                    "form": form,
                    "source_account": data["source_account"],
                    "amount": data["amount"],
                    "merchant_code": data["merchant_code"],
                    "manual_bank_entry": True,
                    "manual_review_token": review_token,
                    "manual_details": {
                        "account_holder_name": data["account_holder_name"],
                        "bank_name": data["bank_name"],
                        "masked_account_number": f"••••{data['account_number'][-4:]}",
                        "ifsc_code": data["ifsc_code"],
                        "account_type": (
                            dict(form.fields["account_type"].choices).get(
                                data["account_type"], "Not specified"
                            )
                            if data["account_type"]
                            else "Not specified"
                        ),
                    },
                })

            request.session.pop("manual_payment_review", None)
            request.session["payment_review"] = {
                "source_account": str(data["source_account"].pk),
                "beneficiary": str(data["beneficiary"].pk) if data["beneficiary"] else "",
                "recipient_method": "saved",
                "amount": str(data["amount"]),
                "merchant_code": data["merchant_code"],
                "idempotency_key": data["idempotency_key"],
            }
            return redirect("payments:review")
    else:
        request.session.pop("manual_payment_review", None)
        initial = {"idempotency_key": str(uuid.uuid4())}
        requested_beneficiary = request.GET.get("beneficiary", "")
        if requested_beneficiary:
            beneficiary = None
            if requested_beneficiary.isascii() and requested_beneficiary.isdecimal():
                beneficiary = Beneficiary.objects.filter(
                    pk=requested_beneficiary,
                    is_active=True,
                ).filter(
                    Q(owner=request.user)
                    | Q(
                        owner__isnull=True,
                        beneficiary_type=Beneficiary.BeneficiaryType.EXTERNAL,
                    )
                ).first()
            if beneficiary is None:
                messages.error(request, "That beneficiary is no longer available.")
            else:
                initial["beneficiary"] = beneficiary.pk
        form = PaymentForm(user=request.user, initial=initial)
    return render(request, "payments/payment_form.html", {"form": form})


@login_required
@never_cache
def payment_review(request):
    if request.method == "POST" and request.POST.get("cancel_manual") == "yes":
        request.session.pop("manual_payment_review", None)
        messages.info(request, "Manual bank details were discarded.")
        return redirect("payments:new")

    if request.method == "POST" and request.POST.get("manual_bank_confirmation") == "yes":
        expected_token = request.session.pop("manual_payment_review", None)
        submitted_token = request.POST.get("manual_review_token", "")
        if not expected_token or not secrets.compare_digest(
            expected_token, submitted_token
        ):
            messages.error(request, "This manual bank-details review has expired. Please start again.")
        else:
            messages.warning(
                request,
                "Manual bank details were validated but cannot be processed: no bank-payment provider is configured. No payment was created and no funds were moved.",
            )
        return redirect("payments:new")

    draft = request.session.get("payment_review")
    if not draft:
        messages.info(request, "Start a payment to review its details.")
        return redirect("payments:new")
    if any(
        field in draft
        for field in (
            "new_beneficiary_name",
            "new_beneficiary_account",
            "new_beneficiary_bank_name",
            "new_beneficiary_nickname",
        )
    ):
        request.session.pop("payment_review", None)
        messages.warning(
            request,
            "An older payment draft contained recipient details. It was discarded; please start again.",
        )
        return redirect("payments:new")
    if request.method == "POST" and request.POST.get("cancel") == "yes":
        request.session.pop("payment_review", None)
        messages.info(request, "Payment cancelled before submission.")
        return redirect("dashboard")

    form = PaymentForm(draft, user=request.user)
    if not form.is_valid():
        request.session.pop("payment_review", None)
        messages.error(request, "The saved payment details are no longer valid. Please start again.")
        return redirect("payments:new")

    review_data = form.cleaned_data.copy()

    if request.method == "POST":
        if request.POST.get("confirm") != "yes":
            return HttpResponse("Confirm the payment using the review button.", status=400)
        data = review_data
        try:
            payment = create_payment(
                customer=request.user,
                account_id=data["source_account"].pk,
                beneficiary_id=data["beneficiary"].pk if data["beneficiary"] else None,
                amount=data["amount"],
                merchant_code=data["merchant_code"],
                idempotency_key=data["idempotency_key"],
            )
        except InsufficientFunds as exc:
            form.add_error("amount", str(exc))
        except IdempotencyConflict as exc:
            form.add_error(None, str(exc) + " Start a new payment from the form.")
        except PaymentError as exc:
            form.add_error(None, str(exc))
        else:
            request.session.pop("payment_review", None)
            return redirect("payments:detail", public_ref=payment.public_ref)

    return render(request, "payments/payment_review.html", {
        "form": form,
        "source_account": review_data["source_account"],
        "beneficiary": review_data["beneficiary"],
        "amount": review_data["amount"],
        "merchant_code": review_data["merchant_code"],
    })


@login_required
def payment_detail(request, public_ref):
    payment = get_object_or_404(
        Payment.objects.select_related(
            "source_account", "beneficiary", "banking_transaction"
        ),
        public_ref=public_ref,
        customer=request.user,
    )
    return render(request, "payments/payment_detail.html", {
        "payment": payment,
        "transaction": payment.banking_transaction,
        "ledger_entries": payment.ledger_entries.select_related("account").all(),
        "fraud_case": FraudCase.objects.filter(payment=payment).first(),
    })


@login_required
def payment_list(request):
    payments = Payment.objects.filter(customer=request.user).select_related(
        "source_account", "beneficiary", "banking_transaction"
    )
    filter_form, payments = _filtered_payments(request, payments)
    page_obj = Paginator(payments, 20).get_page(request.GET.get("page"))
    filters = request.GET.copy()
    filters.pop("page", None)
    return render(request, "payments/transaction_list.html", {
        "page_obj": page_obj,
        "filter_form": filter_form,
        "filter_query": filters.urlencode(),
    })


@login_required
def statement_csv(request):
    payments = _payment_queryset().filter(customer=request.user)
    filter_form, payments = _filtered_payments(request, payments)
    if not filter_form.is_valid():
        return HttpResponse("Invalid statement filters. Review the transaction history form.", status=400)

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="sentinelpay-statement.csv"'
    writer = csv.writer(response)
    writer.writerow([
        "Date and time", "Transaction reference", "Account", "Merchant",
        "Currency", "Requested amount", "Amount debited", "Status",
        "Fraud decision", "Risk score",
    ])
    for payment in payments.order_by("created_at", "pk"):
        writer.writerow([
            timezone.localtime(payment.created_at).isoformat(),
            str(payment.public_ref),
            payment.source_account.masked_ref,
            payment.merchant_code,
            payment.currency,
            str(payment.amount),
            str(-payment.posted_debit) if payment.posted_debit is not None else "0.00",
            payment.get_status_display(),
            payment.fraud_decision,
            payment.fraud_score if payment.fraud_score is not None else "",
        ])
    return response


@login_required
def fraud_center(request):
    _require_fraud_access(request.user)
    review_decisions = ["STEP_UP", "REVIEW", "DECLINE"]
    suspicious = Q(payment__fraud_score__gte=30) | Q(
        payment__fraud_decision__in=review_decisions
    )
    pending_statuses = [
        Transaction.Status.INITIATED,
        Transaction.Status.PENDING,
        Transaction.Status.SUBMITTED,
        Transaction.Status.UNKNOWN,
    ]
    transaction_queryset = Transaction.objects.select_related(
        "account__owner",
        "beneficiary",
        "payment__customer",
        "payment__beneficiary",
    )
    counts = transaction_queryset.aggregate(
        total=Count("pk"),
        succeeded=Count("pk", filter=Q(transaction_status=Transaction.Status.SUCCEEDED)),
        failed=Count("pk", filter=Q(transaction_status=Transaction.Status.FAILED)),
        pending=Count("pk", filter=Q(transaction_status__in=pending_statuses)),
        held=Count("pk", filter=Q(transaction_status=Transaction.Status.HELD_FOR_REVIEW)),
        rejected=Count("pk", filter=Q(transaction_status=Transaction.Status.REJECTED)),
        suspicious=Count("pk", filter=suspicious),
        investigation_required=Count(
            "pk",
            filter=suspicious
            | Q(
                transaction_status__in=[
                    Transaction.Status.HELD_FOR_REVIEW,
                    Transaction.Status.REJECTED,
                ]
            ),
        ),
        total_amount=Sum("amount"),
        average_risk_score=Avg("payment__fraud_score"),
        assessed=Count("pk", filter=Q(payment__fraud_score__isnull=False)),
        low_risk=Count(
            "pk",
            filter=Q(payment__fraud_score__gte=0, payment__fraud_score__lt=30),
        ),
        medium_risk=Count(
            "pk",
            filter=Q(payment__fraud_score__gte=30, payment__fraud_score__lt=60),
        ),
        high_risk=Count(
            "pk",
            filter=Q(payment__fraud_score__gte=60, payment__fraud_score__lt=80),
        ),
        critical_risk=Count("pk", filter=Q(payment__fraud_score__gte=80)),
    )
    counts["average_risk_score"] = counts["average_risk_score"] or 0
    counts["total_amount"] = counts["total_amount"] or 0
    risk_total = max(counts["assessed"], 1)
    risk_distribution = [
        {"label": "Low risk · 0–29", "count": counts["low_risk"], "width": int(counts["low_risk"] * 100 / risk_total), "class": "risk-low"},
        {"label": "Medium risk · 30–59", "count": counts["medium_risk"], "width": int(counts["medium_risk"] * 100 / risk_total), "class": "risk-medium"},
        {"label": "High risk · 60–79", "count": counts["high_risk"], "width": int(counts["high_risk"] * 100 / risk_total), "class": "risk-high"},
        {"label": "Critical risk · 80–100", "count": counts["critical_risk"], "width": int(counts["critical_risk"] * 100 / risk_total), "class": "risk-critical"},
    ]
    cases = FraudCase.objects.select_related(
        "payment", "payment__customer", "payment__source_account", "assigned_reviewer"
    ).filter(status__in=[
        FraudCase.Status.NEW, FraudCase.Status.INVESTIGATING, FraudCase.Status.ESCALATED,
    ])
    filter_form = TransactionMonitorFilterForm(request.GET)
    transactions = filter_form.apply_to(transaction_queryset)
    attention_transactions = transaction_queryset.filter(
        suspicious
        | Q(
            transaction_status__in=[
                Transaction.Status.HELD_FOR_REVIEW,
                Transaction.Status.REJECTED,
            ]
        )
    ).order_by("-created_at", "-pk")

    attention_page = Paginator(attention_transactions, 5).get_page(
        request.GET.get("attention_page")
    )
    cases_page = Paginator(
        cases.order_by("-created_at", "-pk"), 5
    ).get_page(request.GET.get("cases_page"))
    recent_page = Paginator(
        transaction_queryset.order_by("-created_at", "-pk"), 5
    ).get_page(request.GET.get("recent_page"))
    transactions_page = Paginator(
        transactions.order_by("-created_at", "-pk"), 5
    ).get_page(request.GET.get("page"))

    filter_params = request.GET.copy()
    for param in ("page", "attention_page", "cases_page", "recent_page"):
        filter_params.pop(param, None)

    return render(request, "payments/fraud_center.html", {
        "transactions": transactions_page,
        "attention_transactions": attention_page,
        "recent_transactions": recent_page,
        "cases": cases_page,
        "metrics": counts,
        "risk_distribution": risk_distribution,
        "filter_form": filter_form,
        "filter_query": filter_params.urlencode(),
    })


@login_required
def fraud_transaction_detail(request, transaction_id):
    _require_fraud_access(request.user)
    transaction_record = get_object_or_404(
        Transaction.objects.select_related(
            "account__owner",
            "beneficiary",
            "payment__customer",
            "payment__source_account",
            "payment__beneficiary",
        ),
        pk=transaction_id,
    )
    payment = (
        transaction_record.payment
        if transaction_record.payment_id is not None
        else None
    )
    AuditEvent.objects.create(
        actor=request.user,
        action="FRAUD_TRANSACTION_VIEWED",
        object_type="Transaction",
        object_id=transaction_record.pk,
        correlation_id=payment.public_ref if payment else None,
        metadata={
            "status": transaction_record.transaction_status,
            "fraud_decision": payment.fraud_decision if payment else None,
            "fraud_score": payment.fraud_score if payment else None,
        },
    )
    fraud_case = (
        FraudCase.objects.filter(payment_id=payment.pk).first()
        if payment is not None
        else None
    )
    return render(request, "payments/fraud_transaction_detail.html", {
        "transaction": transaction_record,
        "payment": payment,
        "fraud_case": fraud_case,
        "investigation_history": AuditEvent.objects.filter(
            object_type="Transaction",
            object_id=str(transaction_record.pk),
        ).select_related("actor").order_by("-created_at", "-pk"),
    })


@login_required
def fraud_case_detail(request, case_id):
    _require_fraud_access(request.user)
    fraud_case = get_object_or_404(
        FraudCase.objects.select_related(
            "payment", "payment__customer", "payment__source_account", "payment__beneficiary",
            "assigned_reviewer",
        ),
        pk=case_id,
    )
    form = FraudCaseUpdateForm(request.POST or None, initial={"status": fraud_case.status})
    if request.method == "POST" and form.is_valid():
        new_status = form.cleaned_data["status"]
        if new_status not in CASE_TRANSITIONS[fraud_case.status]:
            form.add_error("status", "This case cannot transition from its current status.")
        else:
            with transaction.atomic():
                fraud_case = FraudCase.objects.select_for_update().get(pk=fraud_case.pk)
                old_status = fraud_case.status
                if new_status not in CASE_TRANSITIONS[old_status]:
                    form.add_error("status", "This case was updated by another reviewer. Refresh and try again.")
                else:
                    fraud_case.status = new_status
                    fraud_case.assigned_reviewer = request.user
                    fraud_case.save(update_fields=["status", "assigned_reviewer", "updated_at"])
                    AuditEvent.objects.create(
                        actor=request.user,
                        action="FRAUD_CASE_UPDATED",
                        object_type="FraudCase",
                        object_id=str(fraud_case.pk),
                        correlation_id=fraud_case.payment.public_ref,
                        metadata={
                            "from_status": old_status,
                            "to_status": new_status,
                            "note": form.cleaned_data["analyst_note"],
                        },
                    )
                    messages.success(request, "Case update recorded in the audit trail.")
                    return redirect("payments:fraud-case", case_id=fraud_case.pk)

    return render(request, "payments/fraud_case_detail.html", {
        "fraud_case": fraud_case,
        "form": form,
        "payment": fraud_case.payment,
        "case_history": AuditEvent.objects.filter(
            object_type="FraudCase", object_id=str(fraud_case.pk)
        ).order_by("-created_at", "-pk"),
    })
