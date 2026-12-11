# SentinelPay UI Screenshot Guide

All images below are genuine browser captures of the existing Django application, populated only with synthetic demo data in an isolated SQLite database. No real bank network was contacted and no real funds moved.

| Screenshot | Screen / purpose | Inputs, operations and outputs |
|---|---|---|
| [01_login.png](../Screenshots/01_login.png) | Login | Username and password; starts authenticated session for a demo customer. |
| [02_registration.png](../Screenshots/02_registration.png) | Customer registration | Username, name, email, password and confirmation; creates synthetic customer/account. |
| [03_customer_dashboard.png](../Screenshots/03_customer_dashboard.png) | Main dashboard | Dashboard welcome hero and payment action; account, profile, risk and monitoring details are shown in their separate screenshots. |
| [04_customer_account_overview.png](../Screenshots/04_customer_account_overview.png) | Account overview | Masked account reference, balances, type, holder, synthetic branch and fictional IFSC/CIF details. |
| [05_beneficiary_management.png](../Screenshots/05_beneficiary_management.png) | Beneficiary management | List/edit/remove saved recipients; account values masked. |
| [06_add_beneficiary.png](../Screenshots/06_add_beneficiary.png) | Add beneficiary | Beneficiary identity, nickname, bank, IFSC, account type and account number; verification flow. |
| [07_payment_initiation.png](../Screenshots/07_payment_initiation.png) | Payment initiation | Source account, saved recipient/manual details, amount and local simulator choice. |
| [12_payment_review.png](../Screenshots/12_payment_review.png) | Payment review | Review source, recipient, masked destination, amount and simulated route before confirmation. |
| [13_successful_payment_receipt.png](../Screenshots/13_successful_payment_receipt.png) | Successful receipt | Final status, references, risk outcome, simulator code and posted ledger debit. |
| [08_transaction_history.png](../Screenshots/08_transaction_history.png) | Transaction history | Account-scoped rows, status/risk filters, references and receipt links. |
| [09_payment_history.png](../Screenshots/09_payment_history.png) | Payment history / statement | Customer-scoped payment filters and CSV statement download. |
| [14_fraud_monitoring_dashboard.png](../Screenshots/14_fraud_monitoring_dashboard.png) | Fraud monitoring | Staff-only metrics, risk distribution, attention queue, open cases and transaction filters. |
| [15_fraud_case_management.png](../Screenshots/15_fraud_case_management.png) | Fraud case management | Payment screening evidence, case status, reviewer note and audit timeline. |
| [10_risk_scoring.png](../Screenshots/10_risk_scoring.png) | Risk scoring dashboard | Customer-scoped period, risk trend, distribution, assessed transactions, CSV and print action. |
| [16_risk_distribution_analytics.png](../Screenshots/16_risk_distribution_analytics.png) | Risk distribution | Monitoring risk bands based on calculated deterministic scores. |
| [11_customer_profile.png](../Screenshots/11_customer_profile.png) | Customer profile | Personal contact details; KYC and risk remain system-managed. |
| [17_payment_statement_and_reports.png](../Screenshots/17_payment_statement_and_reports.png) | Payment statement view | Filtered payment history and CSV export entry point. |
| [18_analytics_export.png](../Screenshots/18_analytics_export.png) | Analytics export view | Reporting period, risk exposure, score trend and distribution with export controls. |

The synthetic example IFSC and branch shown in these images are configuration values for the simulation, not real bank details. The registration example also displays an illustrative opening system credit.
