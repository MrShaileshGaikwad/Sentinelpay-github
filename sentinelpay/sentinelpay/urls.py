from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from banking import views as banking_views

urlpatterns = [
    path("admin/", admin.site.urls),
    path("login/", auth_views.LoginView.as_view(template_name="registration/login.html"), name="login"),
    path("register/", banking_views.register, name="register"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("", banking_views.dashboard, name="dashboard"),
    path("risk-scoring/", banking_views.risk_scoring, name="risk-scoring"),
    path("analytics.csv", banking_views.analytics_csv, name="analytics-csv"),
    path("profile/", banking_views.customer_profile, name="customer-profile"),
    path(
        "operations/account-credit/",
        banking_views.customer_account_credit,
        name="customer-account-credit",
    ),
    path(
        "operations/",
        banking_views.administration,
        name="administration",
    ),
    path("beneficiaries/", banking_views.beneficiary_list, name="beneficiary-list"),
    path(
        "beneficiaries/add/",
        banking_views.beneficiary_create,
        name="beneficiary-create",
    ),
    path(
        "beneficiaries/<int:beneficiary_id>/edit/",
        banking_views.beneficiary_edit,
        name="beneficiary-edit",
    ),
    path(
        "beneficiaries/<int:beneficiary_id>/remove/",
        banking_views.beneficiary_delete,
        name="beneficiary-delete",
    ),
    path("transactions/", banking_views.transaction_history, name="transaction-history"),
    path(
        "api/transactions/recent/",
        banking_views.recent_transactions_api,
        name="recent-transactions-api",
    ),
    path("payments/", include("payments.urls")),
]
