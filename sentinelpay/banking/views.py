from datetime import date, datetime, time
from decimal import Decimal
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction as db_transaction
from django.db.models import Count, Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from django.views.decorators.http import require_POST

from .forms import (
    BeneficiaryForm,
    CustomerProfileForm,
    CustomerRegistrationForm,
    TransactionHistoryFilterForm,
)
from .models import (
    BankAccount,
    Beneficiary,
    Customer,
    Transaction,
    generate_account_ref,
    generate_beneficiary_destination_ref,
)
from .security import account_number_fingerprint, encrypt_account_number
from .services import INITIAL_ACCOUNT_CREDIT, credit_account
from payments.models import Payment


def register(request):
    if request.user.is_authenticated:
        return redirect("dashboard")

    form = CustomerRegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with db_transaction.atomic():
            user = form.save()
            Customer.objects.create(
                user=user,
                first_name=user.first_name,
                last_name=user.last_name,
                email=user.email,
            )
            account = BankAccount.objects.create(
                owner=user,
                account_ref=generate_account_ref(),
                account_type=BankAccount.AccountType.SAVINGS,
                currency="INR",
                account_status=BankAccount.AccountStatus.ACTIVE,
                opened_at=timezone.now(),
            )
            credit_account(
                account_id=account.pk,
                amount=INITIAL_ACCOUNT_CREDIT,
                transaction_type=Transaction.Type.SYSTEM_CREDIT,
                description="Initial Account Credit",
            )
        login(request, user)
        messages.success(request, "Your SentinelPay account has been created.")
        return redirect("dashboard")

    return render(request, "registration/register.html", {"form": form})


def _customer_profile(user):
    profile, _ = Customer.objects.get_or_create(
        user=user,
        defaults={
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
        },
    )
    return profile


@login_required
def dashboard(request):
    # Every queryset is scoped to request.user on the server. Frontend hiding is not a control.
    profile = _customer_profile(request.user)
    payments = Payment.objects.filter(customer=request.user)
    today = timezone.localdate()
    current_month_start = date(today.year, today.month, 1)
    if today.month == 12:
        next_month_start = date(today.year + 1, 1, 1)
    else:
        next_month_start = date(today.year, today.month + 1, 1)
    month_summary = payments.filter(
        created_at__gte=timezone.make_aware(
            datetime.combine(current_month_start, time.min)
        ),
        created_at__lt=timezone.make_aware(
            datetime.combine(next_month_start, time.min)
        ),
    ).aggregate(
        count=Count("pk", filter=Q(status=Payment.Status.SUCCEEDED)),
        spend=Sum("amount", filter=Q(status=Payment.Status.SUCCEEDED)),
    )

    months = []
    for offset in reversed(range(6)):
        month_number = today.month - offset
        year = today.year
        while month_number <= 0:
            month_number += 12
            year -= 1
        month_start = date(year, month_number, 1)
        if month_number == 12:
            next_month = date(year + 1, 1, 1)
        else:
            next_month = date(year, month_number + 1, 1)
        totals = payments.filter(
            created_at__gte=timezone.make_aware(datetime.combine(month_start, time.min)),
            created_at__lt=timezone.make_aware(datetime.combine(next_month, time.min)),
            status=Payment.Status.SUCCEEDED,
        ).aggregate(spend=Sum("amount"))["spend"]
        months.append({"label": month_start.strftime("%b"), "spend": totals or 0})

    max_spend = max((month["spend"] for month in months), default=0)
    for month in months:
        month["height"] = int(month["spend"] / max_spend * 100) if max_spend else 0

    context = {
        "customer_profile": profile,
        "accounts": request.user.accounts.all(),
        "recent_transactions": Transaction.objects.filter(
            account__owner=request.user
        ).select_related("account", "beneficiary", "payment")[:10],
        "transaction_poll_interval_ms": settings.TRANSACTION_MONITOR_POLL_INTERVAL_MS,
        "recent_payments": payments.select_related(
            "source_account", "banking_transaction"
        )[:10],
        "successful_count": payments.filter(status=Payment.Status.SUCCEEDED).count(),
        "monthly_payment_count": month_summary["count"] or 0,
        "monthly_spend": month_summary["spend"] or 0,
        "open_payment_count": payments.filter(
            status__in=[Payment.Status.HELD_FOR_REVIEW, Payment.Status.UNKNOWN, Payment.Status.SUBMITTED]
        ).count(),
        "monthly_activity": months,
    }
    return render(request, "banking/dashboard.html", context)


@never_cache
@require_GET
def recent_transactions_api(request):
    if not request.user.is_authenticated:
        return JsonResponse({"detail": "Authentication required."}, status=401)

    transactions = (
        Transaction.objects.filter(account__owner=request.user)
        .select_related("payment", "beneficiary")
        .order_by("-created_at")[:10]
    )
    results = []
    for item in transactions:
        payment = item.payment
        results.append(
            {
                "reference": str(item.transaction_reference),
                "transaction_type": item.get_transaction_type_display(),
                "description": item.beneficiary.name if item.beneficiary_id else item.description,
                "amount": str(item.amount),
                "currency": item.currency,
                "status": item.transaction_status,
                "status_display": item.get_transaction_status_display(),
                "created_at": timezone.localtime(item.created_at).isoformat(),
                "processed_at": (
                    timezone.localtime(item.processed_at).isoformat()
                    if item.processed_at
                    else None
                ),
                "processing_time_ms": item.processing_time_ms,
                "fraud_decision": payment.fraud_decision if payment else "",
                "fraud_decision_display": (
                    payment.displayed_fraud_decision if payment else ""
                ),
                "fraud_score": payment.fraud_score if payment else None,
                "risk_category": payment.fraud_risk_category if payment else None,
                "channel": item.channel,
                "detail_url": (
                    reverse("payments:detail", kwargs={"public_ref": payment.public_ref})
                    if payment
                    else None
                ),
            }
        )
    return JsonResponse({"results": results})


@login_required
def transaction_history(request):
    transactions = Transaction.objects.filter(
        account__owner=request.user
    ).select_related("account", "beneficiary", "payment").order_by("-created_at", "-pk")
    filter_form = TransactionHistoryFilterForm(request.GET)
    if filter_form.is_valid():
        transactions = filter_form.apply_to(transactions)
    else:
        transactions = transactions.none()
    page_obj = Paginator(transactions, 25).get_page(request.GET.get("page"))
    filters = request.GET.copy()
    filters.pop("page", None)
    return render(
        request,
        "banking/transaction_history.html",
        {
            "page_obj": page_obj,
            "filter_form": filter_form,
            "filter_query": filters.urlencode(),
        },
    )


@login_required
def customer_profile(request):
    profile = _customer_profile(request.user)
    form = CustomerProfileForm(request.POST or None, instance=profile)
    if request.method == "POST" and form.is_valid():
        with db_transaction.atomic():
            profile = form.save()
            user = request.user
            user.first_name = profile.first_name
            user.last_name = profile.last_name
            user.email = profile.email
            user.save(update_fields=["first_name", "last_name", "email"])
        messages.success(request, "Your customer profile has been updated.")
        return redirect("dashboard")
    return render(
        request,
        "banking/customer_profile.html",
        {"form": form, "customer_profile": profile},
    )


@login_required
@never_cache
def beneficiary_list(request):
    beneficiaries = Beneficiary.objects.filter(
        owner=request.user,
        is_active=True,
    ).order_by("nickname", "name", "pk")
    return render(
        request,
        "banking/beneficiary_list.html",
        {"beneficiaries": beneficiaries},
    )


@login_required
@never_cache
def beneficiary_create(request):
    return_to_payment = (
        request.POST.get("next") if request.method == "POST" else request.GET.get("next")
    ) == "payment"
    form = BeneficiaryForm(
        request.POST or None,
        user=request.user,
    )
    if request.method == "POST" and form.is_valid():
        account_number = form.cleaned_data["account_number"]
        fingerprint = account_number_fingerprint(account_number)
        try:
            with db_transaction.atomic():
                beneficiary = form.save(commit=False)
                beneficiary.owner = request.user
                beneficiary.destination_ref = generate_beneficiary_destination_ref()
                beneficiary.encrypted_account_number = encrypt_account_number(account_number)
                beneficiary.account_number_fingerprint = fingerprint
                beneficiary.account_number_last4 = account_number[-4:]
                beneficiary.verification_status = Beneficiary.VerificationStatus.NOT_VERIFIED
                beneficiary.save()
        except IntegrityError:
            if Beneficiary.objects.filter(
                owner=request.user,
                account_number_fingerprint=fingerprint,
            ).exists():
                form.add_error(
                    "account_number",
                    "A beneficiary with these account details already exists.",
                )
            else:
                raise
        else:
            messages.success(request, "Beneficiary saved.")
            if return_to_payment:
                return redirect(f"{reverse('payments:new')}?beneficiary={beneficiary.pk}")
            return redirect("beneficiary-list")

    return render(
        request,
        "banking/beneficiary_form.html",
        {
            "form": form,
            "page_title": "Add a beneficiary",
            "submit_label": "Save beneficiary",
            "return_to_payment": return_to_payment,
        },
    )


@login_required
@never_cache
def beneficiary_edit(request, beneficiary_id):
    beneficiary = Beneficiary.objects.filter(
        pk=beneficiary_id,
        owner=request.user,
        is_active=True,
    ).first()
    if beneficiary is None:
        raise Http404

    form = BeneficiaryForm(
        request.POST or None,
        instance=beneficiary,
        user=request.user,
    )
    if request.method == "POST" and form.is_valid():
        account_number = form.cleaned_data["account_number"]
        fingerprint = (
            account_number_fingerprint(account_number) if account_number else ""
        )
        try:
            with db_transaction.atomic():
                updated_beneficiary = form.save(commit=False)
                if account_number:
                    updated_beneficiary.destination_ref = (
                        generate_beneficiary_destination_ref()
                    )
                    updated_beneficiary.encrypted_account_number = (
                        encrypt_account_number(account_number)
                    )
                    updated_beneficiary.account_number_fingerprint = fingerprint
                    updated_beneficiary.account_number_last4 = account_number[-4:]
                    updated_beneficiary.verification_status = (
                        Beneficiary.VerificationStatus.NOT_VERIFIED
                    )
                updated_beneficiary.save()
        except IntegrityError:
            if account_number and Beneficiary.objects.filter(
                owner=request.user,
                account_number_fingerprint=fingerprint,
            ).exclude(pk=beneficiary.pk).exists():
                form.add_error(
                    "account_number",
                    "A beneficiary with these account details already exists.",
                )
            else:
                raise
        else:
            messages.success(request, "Beneficiary details updated.")
            return redirect("beneficiary-list")

    return render(
        request,
        "banking/beneficiary_form.html",
        {
            "form": form,
            "page_title": "Edit beneficiary",
            "submit_label": "Save changes",
            "beneficiary": beneficiary,
        },
    )


@login_required
@never_cache
@require_POST
def beneficiary_delete(request, beneficiary_id):
    updated = Beneficiary.objects.filter(
        pk=beneficiary_id,
        owner=request.user,
        is_active=True,
    ).update(is_active=False, account_number_fingerprint=None)
    if updated:
        messages.success(request, "Beneficiary removed from your active list.")
    else:
        messages.error(request, "That beneficiary is no longer available.")
    return redirect("beneficiary-list")
