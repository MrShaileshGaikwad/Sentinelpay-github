import re
from decimal import Decimal

from django import forms
from django.db.models import Q

from banking.models import BankAccount, Beneficiary, Transaction

from .gateway import SIMULATED_BANK_TRANSFER_CODE, SIMULATOR_MERCHANTS
from .models import FraudCase, Payment


class BeneficiaryChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        if not obj.has_bank_account:
            label = str(obj)
            return f"{label} (Project-wide)" if obj.owner_id is None else label
        name = obj.nickname or obj.name
        bank = obj.bank_name or "Merchant"
        label = f"{name} · {bank} · {obj.masked_destination}"
        if obj.beneficiary_type == Beneficiary.BeneficiaryType.INTERNAL:
            label += " · SentinelPay customer"
        if obj.bank_code:
            label += f" · {obj.bank_code}"
        if obj.has_bank_account:
            label += f" · {obj.get_verification_status_display()}"
        if obj.owner_id is None:
            label += " · Project-wide"
        return label


class BankAccountChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return (
            f"{obj.masked_ref} · {obj.currency} "
            f"{obj.balance:,.2f} available"
        )


class PaymentForm(forms.Form):
    recipient_method = forms.ChoiceField(
        choices=[
            ("saved", "Use a saved beneficiary or merchant"),
            ("manual", "Enter bank details manually"),
        ],
        initial="saved",
        widget=forms.RadioSelect,
        label="Payment recipient",
    )
    source_account = BankAccountChoiceField(queryset=BankAccount.objects.none())
    beneficiary = BeneficiaryChoiceField(
        queryset=Beneficiary.objects.none(),
        required=False,
        help_text="Project-wide beneficiaries are shared across customers; your personal beneficiaries are only visible to you.",
        widget=forms.Select(attrs={"data-beneficiary-select": "true"}),
    )
    account_holder_name = forms.CharField(
        required=False, max_length=150, label="Account holder name"
    )
    bank_name = forms.CharField(
        required=False, max_length=100, label="Bank name"
    )
    account_number = forms.CharField(
        required=False,
        max_length=18,
        label="Account number",
        widget=forms.PasswordInput(
            attrs={"autocomplete": "new-password", "inputmode": "numeric"},
            render_value=False,
        ),
    )
    confirm_account_number = forms.CharField(
        required=False,
        max_length=18,
        label="Confirm account number",
        widget=forms.PasswordInput(
            attrs={"autocomplete": "new-password", "inputmode": "numeric"},
            render_value=False,
        ),
    )
    ifsc_code = forms.CharField(
        required=False,
        max_length=11,
        label="IFSC code",
        widget=forms.TextInput(
            attrs={"autocapitalize": "characters", "autocomplete": "off"}
        ),
    )
    account_type = forms.ChoiceField(
        required=False,
        label="Account type",
        choices=[
            ("", "Select account type"),
            ("SAVINGS", "Savings"),
            ("CURRENT", "Current"),
        ],
    )
    amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        widget=forms.TextInput(
            attrs={"inputmode": "decimal", "autocomplete": "off"}
        ),
    )
    merchant_code = forms.ChoiceField(
        choices=[
            (code, f"{name} ({code})")
            for code, (name, _) in SIMULATOR_MERCHANTS.items()
            if code != SIMULATED_BANK_TRANSFER_CODE
        ]
    )
    idempotency_key = forms.CharField(max_length=64, widget=forms.HiddenInput)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound and "recipient_method" not in self.data:
            self.data = self.data.copy()
            self.data["recipient_method"] = "saved"
        # Limiting the querysets is the server-side ownership check. A foreign ID fails validation.
        self.fields["source_account"].queryset = user.accounts.filter(
            account_status=BankAccount.AccountStatus.ACTIVE
        )
        if not self.fields["source_account"].queryset.exists():
            self.fields["source_account"].help_text = (
                "No active accounts are linked to this user. Sign in as a demo customer "
                "or ask an administrator to link an account."
            )

        beneficiaries = (
            Beneficiary.objects.filter(is_active=True)
            .filter(
                Q(owner=user)
                | Q(
                    owner__isnull=True,
                    beneficiary_type=Beneficiary.BeneficiaryType.EXTERNAL,
                )
            )
            .order_by("name")
        )
        self.fields["beneficiary"].queryset = beneficiaries
        if not beneficiaries.exists():
            self.fields["beneficiary"].help_text = (
                "No active beneficiaries are available. You can still make a merchant "
                "payment without selecting one."
            )
        initial_beneficiary = beneficiaries.filter(
            pk=self.initial.get("beneficiary")
        ).first()
        if (
            initial_beneficiary
            and initial_beneficiary.beneficiary_type
            == Beneficiary.BeneficiaryType.INTERNAL
        ):
            self.fields["merchant_code"].choices = [
                *self.fields["merchant_code"].choices,
                (SIMULATED_BANK_TRANSFER_CODE, "Internal SentinelPay transfer"),
            ]
            self.initial.setdefault(
                "merchant_code", SIMULATED_BANK_TRANSFER_CODE
            )
        if (
            self.is_bound
            and self.data.get(self.add_prefix("merchant_code"))
            == SIMULATED_BANK_TRANSFER_CODE
        ):
            selected_beneficiary = beneficiaries.filter(
                pk=self.data.get(self.add_prefix("beneficiary"))
            ).first()
            if selected_beneficiary and selected_beneficiary.has_bank_account:
                self.fields["merchant_code"].choices = [
                    *self.fields["merchant_code"].choices,
                    (
                        SIMULATED_BANK_TRANSFER_CODE,
                        f"Bank Transfer ({SIMULATED_BANK_TRANSFER_CODE})",
                    ),
                ]

    def clean_account_number(self):
        value = self.cleaned_data.get("account_number", "")
        if value and not re.fullmatch(r"\d{9,18}", value):
            raise forms.ValidationError(
                "Enter an account number containing 9 to 18 digits."
            )
        return value

    def clean_confirm_account_number(self):
        value = self.cleaned_data.get("confirm_account_number", "")
        if value and not re.fullmatch(r"\d{9,18}", value):
            raise forms.ValidationError(
                "Enter an account number containing 9 to 18 digits."
            )
        return value

    def clean_ifsc_code(self):
        value = self.cleaned_data.get("ifsc_code", "").upper()
        if value and not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", value):
            raise forms.ValidationError(
                "Enter a valid 11-character Indian IFSC code."
            )
        return value

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("recipient_method") == "manual":
            required_fields = {
                "account_holder_name": "Enter the account holder's name.",
                "bank_name": "Enter the bank name.",
                "account_number": "Enter the account number.",
                "confirm_account_number": "Confirm the account number.",
                "ifsc_code": "Enter the IFSC code.",
            }
            for field_name, error in required_fields.items():
                if not cleaned_data.get(field_name) and not self.has_error(field_name):
                    self.add_error(field_name, error)

            account_number = cleaned_data.get("account_number")
            confirmation = cleaned_data.get("confirm_account_number")
            if account_number and confirmation and account_number != confirmation:
                self.add_error(
                    "confirm_account_number",
                    "The account numbers do not match.",
                )
            if cleaned_data.get("beneficiary"):
                self.add_error(
                    "beneficiary",
                    "Choose manual bank details or a saved beneficiary, not both.",
                )
        elif any(
            cleaned_data.get(field_name)
            for field_name in (
                "account_holder_name",
                "bank_name",
                "account_number",
                "confirm_account_number",
                "ifsc_code",
                "account_type",
            )
        ):
            self.add_error(
                "recipient_method",
                "Select manual bank details to enter a bank account.",
            )

        beneficiary = cleaned_data.get("beneficiary")
        if (
            cleaned_data.get("recipient_method") == "saved"
            and beneficiary
            and beneficiary.beneficiary_type
            == Beneficiary.BeneficiaryType.INTERNAL
            and cleaned_data.get("merchant_code")
        ):
            cleaned_data["merchant_code"] = SIMULATED_BANK_TRANSFER_CODE

        return cleaned_data


class PaymentFilterForm(forms.Form):
    search = forms.CharField(required=False, max_length=64, label="Reference or merchant")
    status = forms.ChoiceField(
        required=False, choices=[("", "All statuses"), *Payment.Status.choices]
    )
    risk = forms.ChoiceField(
        required=False,
        choices=[
            ("", "All risk levels"),
            ("LOW", "Low"),
            ("MEDIUM", "Medium"),
            ("HIGH", "High"),
            ("CRITICAL", "Critical"),
        ],
    )
    date_from = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    date_to = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    amount_min = forms.DecimalField(required=False, min_value=Decimal("0.01"), decimal_places=2)
    amount_max = forms.DecimalField(required=False, min_value=Decimal("0.01"), decimal_places=2)

    def clean(self):
        cleaned_data = super().clean()
        date_from = cleaned_data.get("date_from")
        date_to = cleaned_data.get("date_to")
        amount_min = cleaned_data.get("amount_min")
        amount_max = cleaned_data.get("amount_max")
        if date_from and date_to and date_from > date_to:
            self.add_error("date_to", "The end date must be on or after the start date.")
        if amount_min is not None and amount_max is not None and amount_min > amount_max:
            self.add_error("amount_max", "The maximum must be at least the minimum.")
        return cleaned_data

    def apply_to(self, queryset):
        if not self.is_valid():
            return queryset
        data = self.cleaned_data
        if data.get("search"):
            queryset = queryset.filter(
                Q(public_ref__icontains=data["search"]) | Q(merchant_code__icontains=data["search"])
            )
        if data.get("status"):
            queryset = queryset.filter(status=data["status"])
        if data.get("date_from"):
            queryset = queryset.filter(created_at__date__gte=data["date_from"])
        if data.get("date_to"):
            queryset = queryset.filter(created_at__date__lte=data["date_to"])
        if data.get("amount_min") is not None:
            queryset = queryset.filter(amount__gte=data["amount_min"])
        if data.get("amount_max") is not None:
            queryset = queryset.filter(amount__lte=data["amount_max"])
        risk = data.get("risk")
        if risk == "LOW":
            queryset = queryset.filter(fraud_score__lt=30)
        elif risk == "MEDIUM":
            queryset = queryset.filter(fraud_score__gte=30, fraud_score__lt=60)
        elif risk == "HIGH":
            queryset = queryset.filter(fraud_score__gte=60, fraud_score__lt=80)
        elif risk == "CRITICAL":
            queryset = queryset.filter(fraud_score__gte=80)
        return queryset


class FraudCaseUpdateForm(forms.Form):
    status = forms.ChoiceField(choices=FraudCase.Status.choices)
    analyst_note = forms.CharField(
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "Record the reason for this case update."}),
    )


class FraudMonitorFilterForm(PaymentFilterForm):
    case_status = forms.ChoiceField(
        required=False,
        choices=[("", "All case statuses"), *FraudCase.Status.choices],
        label="Case status",
    )


class TransactionMonitorFilterForm(forms.Form):
    search = forms.CharField(
        required=False, max_length=64, label="Customer, merchant, or description"
    )
    outcome = forms.ChoiceField(
        required=False,
        choices=[
            ("", "All outcomes"),
            ("SUCCESSFUL", "Successful"),
            ("FAILED", "Failed"),
            ("PENDING", "Pending"),
            ("SUSPICIOUS", "Suspicious"),
            ("REVIEW_HOLD", "REVIEW-HOLD"),
            ("HIGH_RISK", "High risk (60–79)"),
        ],
    )
    amount_min = forms.DecimalField(
        required=False, min_value=Decimal("0.01"), decimal_places=2
    )
    amount_max = forms.DecimalField(
        required=False, min_value=Decimal("0.01"), decimal_places=2
    )

    def clean(self):
        cleaned_data = super().clean()
        amount_min = cleaned_data.get("amount_min")
        amount_max = cleaned_data.get("amount_max")
        if amount_min is not None and amount_max is not None and amount_min > amount_max:
            self.add_error("amount_max", "The maximum must be at least the minimum.")
        return cleaned_data

    def apply_to(self, queryset):
        if not self.is_valid():
            return queryset.none()

        data = self.cleaned_data
        if data.get("search"):
            query = data["search"]
            queryset = queryset.filter(
                Q(description__icontains=query)
                | Q(account__owner__username__icontains=query)
                | Q(account__owner__email__icontains=query)
                | Q(beneficiary__name__icontains=query)
                | Q(payment__merchant_code__icontains=query)
            )
        if data.get("amount_min") is not None:
            queryset = queryset.filter(amount__gte=data["amount_min"])
        if data.get("amount_max") is not None:
            queryset = queryset.filter(amount__lte=data["amount_max"])

        outcome = data.get("outcome")
        if outcome == "SUCCESSFUL":
            queryset = queryset.filter(transaction_status=Transaction.Status.SUCCEEDED)
        elif outcome == "FAILED":
            queryset = queryset.filter(transaction_status=Transaction.Status.FAILED)
        elif outcome == "PENDING":
            queryset = queryset.filter(
                transaction_status__in=[
                    Transaction.Status.INITIATED,
                    Transaction.Status.PENDING,
                    Transaction.Status.SUBMITTED,
                    Transaction.Status.UNKNOWN,
                ]
            )
        elif outcome == "SUSPICIOUS":
            queryset = queryset.filter(
                Q(risk_score__gte=30)
                | Q(payment__fraud_decision__in=["STEP_UP", "REVIEW", "DECLINE"])
            )
        elif outcome == "REVIEW_HOLD":
            queryset = queryset.filter(
                transaction_status=Transaction.Status.HELD_FOR_REVIEW
            )
        elif outcome == "HIGH_RISK":
            queryset = queryset.filter(
                payment__fraud_score__gte=60,
                payment__fraud_score__lt=80,
            )
        return queryset
