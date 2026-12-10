import csv
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction as db_transaction
from django.db.models import Avg, Count, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from django.views.decorators.http import require_POST

from .forms import (
    BeneficiaryForm,
    AdminAccountCreditForm,
    CustomerProfileForm,
    CustomerRegistrationForm,
    TransactionHistoryFilterForm,
)
from .models import (
    BankAccount,
    BankBranch,
    Beneficiary,
    Customer,
    Transaction,
    generate_account_ref,
    generate_beneficiary_destination_ref,
)
from .security import account_number_fingerprint, encrypt_account_number
from .services import INITIAL_ACCOUNT_CREDIT, credit_account
from .services import AccountCreditError
from payments.models import Payment
from fraud_engine.engine import RULES, RULESET_VERSION
from audit.models import AuditEvent
from audit.services import record_event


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
            branch, _ = BankBranch.objects.get_or_create(
                branch_code=settings.SENTINELPAY_BRANCH_CODE,
                defaults={
                    "bank_name": settings.SENTINELPAY_BANK_NAME,
                    "branch_name": settings.SENTINELPAY_BRANCH_NAME,
                    "ifsc_code": settings.SENTINELPAY_IFSC_CODE,
                },
            )
            account = BankAccount.objects.create(
                owner=user,
                account_ref=generate_account_ref(),
                branch=branch,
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
def administration(request):
    if not request.user.is_superuser:
        raise PermissionDenied

    section = request.GET.get("section", "overview")
    if section not in {"overview", "users", "accounts", "transactions", "audit"}:
        section = "overview"
    search = request.GET.get("q", "").strip()
    User = get_user_model()
    page_obj = None

    if section == "users":
        records = User.objects.all().order_by("username")
        if search:
            records = records.filter(
                Q(username__icontains=search)
                | Q(email__icontains=search)
                | Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
            )
        page_obj = Paginator(records, 25).get_page(request.GET.get("page"))
    elif section == "accounts":
        records = BankAccount.objects.select_related("owner").order_by("-created_at", "-pk")
        if search:
            records = records.filter(
                Q(owner__username__icontains=search)
                | Q(account_ref__icontains=search)
            )
        page_obj = Paginator(records, 25).get_page(request.GET.get("page"))
    elif section == "transactions":
        records = Transaction.objects.select_related("account__owner").order_by(
            "-created_at", "-pk"
        )
        if search:
            transaction_filter = (
                Q(description__icontains=search)
                | Q(account__owner__username__icontains=search)
                | Q(transaction_type__icontains=search)
            )
            if search.isdigit():
                transaction_filter |= Q(pk=int(search))
            records = records.filter(transaction_filter)
        page_obj = Paginator(records, 25).get_page(request.GET.get("page"))
    elif section == "audit":
        records = AuditEvent.objects.select_related("actor").order_by("-created_at", "-pk")
        if search:
            records = records.filter(
                Q(actor__username__icontains=search)
                | Q(action__icontains=search)
                | Q(object_type__icontains=search)
                | Q(object_id__icontains=search)
            )
        page_obj = Paginator(records, 25).get_page(request.GET.get("page"))

    filter_params = request.GET.copy()
    filter_params.pop("page", None)
    return render(
        request,
        "banking/administration.html",
        {
            "section": section,
            "search": search,
            "page_obj": page_obj,
            "filter_query": filter_params.urlencode(),
            "user_count": User.objects.count(),
            "account_count": BankAccount.objects.count(),
            "transaction_count": Transaction.objects.count(),
            "audit_count": AuditEvent.objects.count(),
        },
    )


@login_required
def customer_account_credit(request):
    if not request.user.is_superuser:
        raise PermissionDenied

    form = AdminAccountCreditForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            credit = credit_account(
                account_id=form.cleaned_data["account"].pk,
                amount=form.cleaned_data["amount"],
                transaction_type=Transaction.Type.ADMIN_CREDIT,
                description="Superuser account credit",
                actor=request.user,
            )
        except (AccountCreditError, BankAccount.DoesNotExist) as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request,
                f"{credit.amount} {credit.currency} credited successfully "
                f"to {credit.account.owner.get_username()}.",
            )
            return redirect("customer-account-credit")

    return render(
        request,
        "banking/customer_account_credit.html",
        {"form": form},
    )


def _reporting_period(request):
    today = timezone.localdate()
    period = request.GET.get("period", "7d")
    if period not in {"7d", "30d", "90d", "custom"}:
        messages.error(request, "Choose a valid reporting period.")
        period = "7d"

    if period == "custom":
        try:
            start = date.fromisoformat(request.GET["start_date"])
            end = date.fromisoformat(request.GET["end_date"])
            if start > end or (end - start).days > 89 or end > today:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            messages.error(
                request,
                "Choose a valid date range of up to 90 days ending today or earlier.",
            )
            period = "7d"
            end = today
            start = end - timedelta(days=6)
    else:
        end = today
        day_count = {"7d": 7, "30d": 30, "90d": 90}[period]
        start = end - timedelta(days=day_count - 1)

    start_at = timezone.make_aware(datetime.combine(start, time.min))
    end_at = timezone.make_aware(datetime.combine(end + timedelta(days=1), time.min))
    return {
        "period": period,
        "start": start,
        "end": end,
        "start_at": start_at,
        "end_at": end_at,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
    }


def _risk_band(score):
    if score < 30:
        return "LOW"
    if score < 60:
        return "MEDIUM"
    if score < 80:
        return "HIGH"
    return "CRITICAL"


def _customer_analytics(user, start, end, payments):
    start_at = timezone.make_aware(datetime.combine(start, time.min))
    end_at = timezone.make_aware(datetime.combine(end + timedelta(days=1), time.min))
    payment_rows = list(
        payments.filter(created_at__gte=start_at, created_at__lt=end_at)
        .order_by("created_at", "pk")
        .values(
            "public_ref",
            "created_at",
            "amount",
            "currency",
            "status",
            "fraud_score",
            "fraud_decision",
        )
    )
    daily = {}
    for row in payment_rows:
        day = timezone.localtime(row["created_at"]).date()
        stats = daily.setdefault(
            day,
            {
                "date": day.isoformat(),
                "label": day.strftime("%a %d %b"),
                "total": 0,
                "amount": Decimal("0.00"),
                "succeeded": 0,
                "failed": 0,
                "flagged": 0,
                "reviewed": 0,
                "under_review": 0,
                "risk_total": 0,
                "risk_count": 0,
                "low_risk": 0,
                "medium_risk": 0,
                "high_risk": 0,
                "critical_risk": 0,
            },
        )
        stats["total"] += 1
        stats["amount"] += row["amount"]
        if row["status"] == Payment.Status.SUCCEEDED:
            stats["succeeded"] += 1
        if row["status"] in {Payment.Status.FAILED, Payment.Status.REJECTED}:
            stats["failed"] += 1
        if row["fraud_decision"] in {"STEP_UP", "REVIEW", "DECLINE"} or (
            row["fraud_score"] is not None and row["fraud_score"] >= 30
        ):
            stats["flagged"] += 1
        if row["status"] in {Payment.Status.HELD_FOR_REVIEW, Payment.Status.REJECTED} or (
            row["fraud_decision"] in {"REVIEW", "DECLINE"}
        ):
            stats["reviewed"] += 1
        if row["status"] in {
            Payment.Status.HELD_FOR_REVIEW,
            Payment.Status.SUBMITTED,
            Payment.Status.UNKNOWN,
        }:
            stats["under_review"] += 1
        if row["fraud_score"] is not None:
            stats["risk_total"] += row["fraud_score"]
            stats["risk_count"] += 1
            if row["fraud_score"] < 30:
                stats["low_risk"] += 1
            elif row["fraud_score"] < 60:
                stats["medium_risk"] += 1
            elif row["fraud_score"] < 80:
                stats["high_risk"] += 1
            else:
                stats["critical_risk"] += 1

    points = []
    current = start
    while current <= end:
        stats = daily.get(current)
        points.append(
            {
                "date": current.isoformat(),
                "label": current.strftime("%a %d %b"),
                "total": stats["total"] if stats else 0,
                "flagged": stats["flagged"] if stats else 0,
                "amount": str(stats["amount"]) if stats else "0.00",
                "succeeded": stats["succeeded"] if stats else 0,
                "failed": stats["failed"] if stats else 0,
                "reviewed": stats["reviewed"] if stats else 0,
                "under_review": stats["under_review"] if stats else 0,
                "low_risk": stats["low_risk"] if stats else 0,
                "medium_risk": stats["medium_risk"] if stats else 0,
                "high_risk": stats["high_risk"] if stats else 0,
                "critical_risk": stats["critical_risk"] if stats else 0,
                "average_risk": (
                    round(stats["risk_total"] / stats["risk_count"], 1)
                    if stats and stats["risk_count"]
                    else None
                ),
            }
        )
        current += timedelta(days=1)

    selected_payments = payments.filter(created_at__gte=start_at, created_at__lt=end_at)
    assessed = selected_payments.filter(fraud_score__isnull=False)
    band_filters = [
        ("LOW", "Low risk · 0–29", Q(fraud_score__gte=0, fraud_score__lt=30)),
        ("MEDIUM", "Medium risk · 30–59", Q(fraud_score__gte=30, fraud_score__lt=60)),
        ("HIGH", "High risk · 60–79", Q(fraud_score__gte=60, fraud_score__lt=80)),
        ("CRITICAL", "Critical risk · 80–100", Q(fraud_score__gte=80)),
    ]
    assessed_count = assessed.count()
    distribution = []
    for key, label, query in band_filters:
        count = assessed.filter(query).count()
        distribution.append(
            {
                "key": key,
                "label": label,
                "count": count,
                "width": round(count * 100 / assessed_count, 1) if assessed_count else 0,
                "class": f"risk-{key.lower()}",
            }
        )

    summary = selected_payments.aggregate(
        total=Count("pk"),
        volume=Sum("amount"),
        succeeded=Count("pk", filter=Q(status=Payment.Status.SUCCEEDED)),
        failed=Count(
            "pk",
            filter=Q(status__in=[Payment.Status.FAILED, Payment.Status.REJECTED]),
        ),
        flagged=Count(
            "pk",
            filter=Q(fraud_score__gte=30)
            | Q(fraud_decision__in=["STEP_UP", "REVIEW", "DECLINE"]),
        ),
        under_review=Count(
            "pk",
            filter=Q(
                status__in=[
                    Payment.Status.HELD_FOR_REVIEW,
                    Payment.Status.SUBMITTED,
                    Payment.Status.UNKNOWN,
                ]
            ),
        ),
        high_risk_exposure=Sum("amount", filter=Q(fraud_score__gte=60)),
    )
    summary["volume"] = summary["volume"] or Decimal("0.00")
    summary["high_risk_exposure"] = summary["high_risk_exposure"] or Decimal("0.00")
    average_score = assessed.aggregate(value=Avg("fraud_score"))["value"] or 0
    transactions = list(
        assessed.select_related("customer", "source_account")
        .order_by("-created_at", "-pk")
        .values(
            "public_ref",
            "customer__username",
            "amount",
            "currency",
            "fraud_score",
            "status",
            "created_at",
        )[:100]
    )
    for item in transactions:
        item["risk_category"] = _risk_band(item["fraud_score"])
        item["created_at"] = timezone.localtime(item["created_at"]).strftime(
            "%d %b %Y %H:%M"
        )
        item["amount"] = str(item["amount"])

    return {
        "chart_points": points,
        "distribution": distribution,
        "summary": summary,
        "average_score": round(average_score, 1),
        "high_risk_exposure": summary["high_risk_exposure"],
        "assessed_count": assessed_count,
        "risk_transactions": transactions,
        "total_customers": (
            1
            if summary["total"]
            and Customer.objects.filter(user=user, is_active=True).exists()
            else 0
        ),
    }


def _analytics_context(request, user, payments):
    period = _reporting_period(request)
    data = _customer_analytics(
        user,
        period["start"],
        period["end"],
        payments,
    )
    period_days = (period["end"] - period["start"]).days + 1
    previous_start = period["start"] - timedelta(days=period_days)
    previous_start_at = timezone.make_aware(datetime.combine(previous_start, time.min))
    previous_payments = payments.filter(
        created_at__gte=previous_start_at,
        created_at__lt=period["start_at"],
    )
    previous_summary = previous_payments.aggregate(
        volume=Sum("amount"),
        high_risk_exposure=Sum("amount", filter=Q(fraud_score__gte=60)),
        flagged=Count(
            "pk",
            filter=Q(fraud_score__gte=30)
            | Q(fraud_decision__in=["STEP_UP", "REVIEW", "DECLINE"]),
        ),
    )
    previous_volume = previous_summary["volume"] or Decimal("0.00")
    current_volume = data["summary"]["volume"]
    volume_change = (
        round((current_volume - previous_volume) * 100 / previous_volume, 1)
        if previous_volume
        else None
    )
    previous_flagged = previous_summary["flagged"]
    flagged_change = (
        round((data["summary"]["flagged"] - previous_flagged) * 100 / previous_flagged, 1)
        if previous_flagged
        else None
    )
    previous_high_risk = previous_summary["high_risk_exposure"] or Decimal("0.00")
    high_risk_change = (
        round(
            (data["high_risk_exposure"] - previous_high_risk) * 100
            / previous_high_risk,
            1,
        )
        if previous_high_risk
        else None
    )
    return {
        **period,
        **data,
        "volume_change": volume_change,
        "flagged_change": flagged_change,
        "high_risk_change": high_risk_change,
        "period_options": [
            ("7d", "Last 7 days"),
            ("30d", "Last 30 days"),
            ("90d", "Last 90 days"),
            ("custom", "Custom range"),
        ],
        "active_rule_count": len(RULES),
        "ruleset_version": RULESET_VERSION,
    }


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

    analytics = _analytics_context(request, request.user, payments)
    context = {
        "customer_profile": profile,
        "accounts": request.user.accounts.select_related("branch").all(),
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
        "analytics": analytics,
    }
    return render(request, "banking/dashboard.html", context)


@login_required
def risk_scoring(request):
    payments = Payment.objects.filter(customer=request.user)
    analytics = _analytics_context(request, request.user, payments)
    return render(request, "banking/risk_scoring.html", {"analytics": analytics})


@login_required
def analytics_csv(request):
    payments = Payment.objects.filter(customer=request.user)
    analytics = _analytics_context(request, request.user, payments)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="sentinelpay-analytics.csv"'
    writer = csv.writer(response)
    writer.writerow(["Reporting period", analytics["start_date"], analytics["end_date"]])
    writer.writerow(
        [
            "Date",
            "Transaction count",
            "Total amount",
            "Successful",
            "Failed or rejected",
            "Flagged",
            "Under review",
            "Average risk score",
            "Low risk",
            "Medium risk",
            "High risk",
            "Critical risk",
        ]
    )
    for point in analytics["chart_points"]:
        writer.writerow(
            [
                point["date"],
                point["total"],
                point["amount"],
                point["succeeded"],
                point["failed"],
                point["flagged"],
                point["under_review"],
                point["average_risk"] if point["average_risk"] is not None else "",
                point["low_risk"],
                point["medium_risk"],
                point["high_risk"],
                point["critical_risk"],
            ]
        )
    return response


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
    page_obj = Paginator(transactions, 50).get_page(request.GET.get("page"))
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
    internal_verified = None
    internal_values = {
        "account_number": request.POST.get("internal_account_number", "").strip(),
        "ifsc_code": request.POST.get("internal_ifsc_code", "").strip().upper(),
        "nickname": request.POST.get("internal_nickname", "").strip(),
    }
    if request.method == "POST" and request.POST.get("internal_action"):
        destination = BankAccount.objects.select_related(
            "owner", "branch"
        ).filter(
            account_ref=internal_values["account_number"],
            branch__ifsc_code=internal_values["ifsc_code"],
            account_status=BankAccount.AccountStatus.ACTIVE,
            branch__is_active=True,
        ).first()
        if destination is None:
            messages.error(
                request,
                "We could not verify an active SentinelPay account with those details.",
            )
        elif destination.owner_id == request.user.pk:
            messages.error(request, "You cannot add your own account as a beneficiary.")
        elif len(internal_values["nickname"]) > 50:
            messages.error(request, "Nickname must be 50 characters or fewer.")
        else:
            internal_verified = destination
            if request.POST.get("internal_action") == "add":
                if request.POST.get("confirm_internal") != "yes":
                    messages.error(request, "Confirm the verified beneficiary details first.")
                elif Beneficiary.objects.filter(
                    owner=request.user,
                    destination_account=destination,
                ).exists():
                    messages.error(request, "This SentinelPay account is already saved.")
                else:
                    beneficiary = Beneficiary.objects.create(
                        owner=request.user,
                        beneficiary_type=Beneficiary.BeneficiaryType.INTERNAL,
                        destination_account=destination,
                        name=destination.account_holder_name,
                        nickname=internal_values["nickname"],
                        bank_name=destination.bank_name,
                        bank_code=destination.ifsc_code,
                        account_type=destination.account_type,
                        destination_ref=generate_beneficiary_destination_ref(),
                        verification_status=Beneficiary.VerificationStatus.VERIFIED,
                    )
                    record_event(
                        actor=request.user,
                        action="INTERNAL_BENEFICIARY_CREATED",
                        object_type="Beneficiary",
                        object_id=beneficiary.pk,
                        metadata={"destination_account_id": destination.pk},
                    )
                    messages.success(request, "SentinelPay beneficiary saved.")
                    return redirect("beneficiary-list")
        form = BeneficiaryForm(user=request.user)
        return render(
            request,
            "banking/beneficiary_form.html",
            {
                "form": form,
                "page_title": "Add a beneficiary",
                "submit_label": "Save beneficiary",
                "return_to_payment": return_to_payment,
                "internal_verified": internal_verified,
                "internal_values": internal_values,
            },
        )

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
            "internal_verified": internal_verified,
            "internal_values": internal_values,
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
