import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db.models import CharField, Q
from django.db.models.functions import Cast
from django.utils import timezone

from payments.gateway import SIMULATOR_MERCHANTS

from .models import BankAccount, Beneficiary, Customer, Transaction
from .security import account_number_fingerprint


class CustomerRegistrationForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "first_name", "last_name", "email")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["first_name"].required = True
        self.fields["last_name"].required = True
        self.fields["email"].required = True


class AdminAccountCreditForm(forms.Form):
    account = forms.ModelChoiceField(
        queryset=BankAccount.objects.none(),
        label="Customer account",
    )
    amount = forms.DecimalField(
        max_digits=18,
        decimal_places=2,
        min_value=Decimal("0.01"),
        label="Credit amount",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = (
            BankAccount.objects.select_related("owner")
            .filter(account_status=BankAccount.AccountStatus.ACTIVE)
            .order_by("owner__username", "account_ref")
        )
        self.fields["account"].label_from_instance = (
            lambda account: (
                f"{account.owner.get_username()} · {account.masked_ref} "
                f"({account.currency})"
            )
        )


class CustomerProfileForm(forms.ModelForm):
    class Meta:
        model = Customer
        fields = (
            "first_name",
            "last_name",
            "email",
            "phone_number",
            "date_of_birth",
            "address",
        )
        widgets = {
            "date_of_birth": forms.DateInput(attrs={"type": "date"}),
            "address": forms.Textarea(attrs={"rows": 3}),
        }

    def clean_phone_number(self):
        value = self.cleaned_data["phone_number"].strip()
        if not value:
            return ""
        if not re.fullmatch(r"\+?[0-9\s-]+", value):
            raise ValidationError("Enter a valid 10-digit Indian mobile number.")
        digits = re.sub(r"\D", "", value)
        if digits.startswith("91") and len(digits) == 12:
            digits = digits[2:]
        if len(digits) != 10 or digits[0] not in "6789":
            raise ValidationError("Enter a valid 10-digit Indian mobile number.")
        return f"+91 {digits}"

    def clean_date_of_birth(self):
        value = self.cleaned_data.get("date_of_birth")
        if value and value > timezone.localdate():
            raise ValidationError("Date of birth cannot be in the future.")
        return value


class BeneficiaryForm(forms.ModelForm):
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

    class Meta:
        model = Beneficiary
        fields = ("name", "nickname", "bank_name", "bank_code", "account_type")
        labels = {
            "name": "Beneficiary name",
            "bank_code": "IFSC code",
        }
        widgets = {
            "account_type": forms.Select(),
        }

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.is_new = self.instance.pk is None
        self.fields["bank_name"].required = True
        self.fields["bank_code"].required = True
        self.fields["bank_code"].widget.attrs.update(
            {"autocapitalize": "characters", "autocomplete": "off"}
        )
        self.fields["account_type"].choices = [
            ("", "Select account type"),
            *Beneficiary.AccountType.choices,
        ]
        if self.is_new:
            self.fields["account_number"].required = True
            self.fields["confirm_account_number"].required = True

    def clean_name(self):
        return self.cleaned_data["name"].strip()

    def clean_bank_name(self):
        return self.cleaned_data["bank_name"].strip()

    def clean_bank_code(self):
        value = self.cleaned_data["bank_code"].strip().upper()
        if value and not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", value):
            raise ValidationError("Enter a valid 11-character Indian IFSC code.")
        return value

    def clean_account_number(self):
        value = self.cleaned_data.get("account_number", "").strip()
        if value and not re.fullmatch(r"[0-9]{9,18}", value):
            raise ValidationError("Enter an account number containing 9 to 18 digits.")
        return value

    def clean_confirm_account_number(self):
        value = self.cleaned_data.get("confirm_account_number", "").strip()
        if value and not re.fullmatch(r"[0-9]{9,18}", value):
            raise ValidationError("Enter an account number containing 9 to 18 digits.")
        return value

    def clean(self):
        cleaned_data = super().clean()
        account_number = cleaned_data.get("account_number", "")
        confirmation = cleaned_data.get("confirm_account_number", "")
        if account_number and not confirmation:
            self.add_error("confirm_account_number", "Confirm the account number.")
        elif confirmation and not account_number:
            self.add_error("account_number", "Enter the account number.")
        if account_number and confirmation and account_number != confirmation:
            self.add_error("confirm_account_number", "The account numbers do not match.")

        if account_number:
            try:
                fingerprint = account_number_fingerprint(account_number)
            except ImproperlyConfigured as exc:
                self.add_error(None, str(exc))
            else:
                duplicate = Beneficiary.objects.filter(
                    owner=self.user,
                    account_number_fingerprint=fingerprint,
                ).exclude(pk=self.instance.pk)
                if duplicate.exists():
                    self.add_error(
                        "account_number",
                        "A beneficiary with these account details already exists.",
                    )
        return cleaned_data


class TransactionHistoryFilterForm(forms.Form):
    DATE_RANGE_CHOICES = (
        ("all", "All dates"),
        ("today", "Today"),
        ("yesterday", "Yesterday"),
        ("last_7_days", "Last 7 days"),
        ("last_30_days", "Last 30 days"),
        ("this_month", "This month"),
        ("custom", "Custom date range"),
    )

    transaction_type = forms.ChoiceField(
        required=False,
        choices=[("", "All transaction types"), *Transaction.Type.choices],
    )
    date_range = forms.ChoiceField(
        required=False,
        choices=DATE_RANGE_CHOICES,
        initial="all",
    )
    start_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    end_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    status = forms.ChoiceField(
        required=False,
        choices=[("", "All statuses"), *Transaction.Status.choices],
    )
    search = forms.CharField(
        required=False,
        max_length=100,
        label="Search transactions",
        widget=forms.SearchInput(attrs={"placeholder": "Description, reference or merchant"}),
    )

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("date_range") == "custom":
            start_date = cleaned_data.get("start_date")
            end_date = cleaned_data.get("end_date")
            if not start_date:
                self.add_error("start_date", "Choose a start date.")
            if not end_date:
                self.add_error("end_date", "Choose an end date.")
            if start_date and end_date and end_date < start_date:
                self.add_error("end_date", "The end date must be on or after the start date.")
        return cleaned_data

    def apply_to(self, queryset):
        if not self.is_valid():
            return queryset

        data = self.cleaned_data
        if data.get("transaction_type"):
            queryset = queryset.filter(transaction_type=data["transaction_type"])
        if data.get("status"):
            queryset = queryset.filter(transaction_status=data["status"])
        if data.get("search"):
            query = data["search"].strip()
            queryset = queryset.alias(
                _reference_search=Cast("transaction_reference", output_field=CharField())
            )
            search_filter = (
                Q(_reference_search__icontains=query)
                | Q(_reference_search__icontains=query.replace("-", ""))
                | Q(description__icontains=query)
                | Q(beneficiary__name__icontains=query)
                | Q(payment__merchant_code__icontains=query)
                | Q(transaction_type__icontains=query)
            )
            matching_types = [
                value
                for value, label in Transaction.Type.choices
                if query.casefold() in label.casefold()
            ]
            if matching_types:
                search_filter |= Q(transaction_type__in=matching_types)
            matching_merchants = [
                code
                for code, (name, _outcome) in SIMULATOR_MERCHANTS.items()
                if query.casefold() in name.casefold()
            ]
            if matching_merchants:
                search_filter |= Q(payment__merchant_code__in=matching_merchants)
            queryset = queryset.filter(search_filter)

        today = timezone.localdate()
        date_range = data.get("date_range") or "all"
        start_date = None
        end_date = None
        if date_range == "today":
            start_date = end_date = today
        elif date_range == "yesterday":
            start_date = end_date = today - timedelta(days=1)
        elif date_range == "last_7_days":
            start_date, end_date = today - timedelta(days=6), today
        elif date_range == "last_30_days":
            start_date, end_date = today - timedelta(days=29), today
        elif date_range == "this_month":
            start_date = date(today.year, today.month, 1)
            end_date = today
        elif date_range == "custom":
            start_date = data.get("start_date")
            end_date = data.get("end_date")

        if start_date and end_date:
            local_tz = timezone.get_current_timezone()
            start_at = timezone.make_aware(datetime.combine(start_date, time.min), local_tz)
            end_at = timezone.make_aware(
                datetime.combine(end_date + timedelta(days=1), time.min),
                local_tz,
            )
            queryset = queryset.filter(created_at__gte=start_at, created_at__lt=end_at)

        return queryset
