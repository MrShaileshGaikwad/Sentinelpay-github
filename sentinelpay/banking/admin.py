from django.contrib import admin
from django.contrib import messages
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path

from .models import BankAccount, BankBranch, Beneficiary, Customer, Transaction
from .forms import AdminAccountCreditForm
from .services import AccountCreditError, credit_account


@admin.register(BankAccount)
class BankAccountAdmin(admin.ModelAdmin):
    change_list_template = "admin/banking/bankaccount/change_list.html"
    list_display = (
        "account_ref",
        "owner",
        "account_type",
        "bank_name_display",
        "ifsc_display",
        "currency",
        "balance",
        "ledger_balance",
        "account_status",
    )
    search_fields = (
        "account_ref",
        "owner__username",
        "owner__email",
        "branch__branch_name",
        "branch__ifsc_code",
    )

    @admin.display(description="Bank")
    def bank_name_display(self, obj):
        return obj.bank_name

    @admin.display(description="IFSC")
    def ifsc_display(self, obj):
        return obj.ifsc_code

    def get_urls(self):
        custom_urls = [
            path(
                "direct-credit/",
                self.admin_site.admin_view(self.direct_credit),
                name="banking_bankaccount_direct_credit",
            ),
        ]
        return custom_urls + super().get_urls()

    def direct_credit(self, request):
        if not request.user.is_superuser:
            return HttpResponseForbidden("Only a superuser can credit customer accounts.")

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
                return redirect("admin:banking_bankaccount_direct_credit")

        context = {
            **self.admin_site.each_context(request),
            "title": "Credit a customer account",
            "opts": self.model._meta,
            "form": form,
        }
        return TemplateResponse(
            request,
            "admin/banking/bankaccount/direct_credit.html",
            context,
        )


admin.site.register(Customer)
admin.site.register(BankBranch)


@admin.register(Beneficiary)
class BeneficiaryAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "nickname",
        "bank_name",
        "masked_destination",
        "owner",
        "verification_status",
        "is_active",
    )
    list_filter = ("verification_status", "is_active", "account_type")
    search_fields = ("name", "nickname", "bank_name", "bank_code", "owner__username")
    exclude = (
        "encrypted_account_number",
        "account_number_fingerprint",
        "account_number_last4",
    )


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = (
        "transaction_reference",
        "transaction_type",
        "amount",
        "currency",
        "transaction_status",
        "created_at",
    )
    list_filter = ("transaction_type", "transaction_status", "channel")
    readonly_fields = tuple(field.name for field in Transaction._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
