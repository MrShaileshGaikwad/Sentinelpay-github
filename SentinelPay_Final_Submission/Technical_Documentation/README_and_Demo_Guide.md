# SentinelPay Demonstration Guide

## Safety first

Run demonstrations against a disposable SQLite database and use synthetic names, accounts and balances. Do not reset or reseed an existing MyBank/project database. Do not enter real bank account numbers, IFSCs, Aadhaar/PAN values or passwords. The application is a simulation and no actual funds move.

## Suggested viva flow

1. Register a demo customer and show the synthetic account overview.
2. Explain that registration creates an illustrative system credit and fictional bank/branch identifiers.
3. Add/verify an internal beneficiary against another pre-seeded SentinelPay account; show masked account number and simulated IFSC.
4. Initiate a payment, pause on review, explain the confirmation boundary, then select a simulator outcome.
5. Show a successful receipt and ledger debit; contrast a decline or timeout where no debit is posted.
6. Demonstrate a high-risk held transaction, risk reasons, staff monitoring and case review.
7. Open transaction history, customer risk analytics and CSV statement/analytics exports.
8. Explain authorization boundaries, audit events and why the rules engine is not an ML model.

## Runtime/demo setup

Follow the repository README and local environment instructions. Set `DJANGO_SECRET_KEY` and `BANK_DETAILS_ENCRYPTION_KEY` only in the local environment, keep `.env` out of source control, and use `DB_ENGINE=sqlite` for a disposable database. Do not copy any temporary screenshot-run credential or key from the developer environment.

## Verified test commands

Run from the `sentinelpay` project directory:

```powershell
python manage.py check
python -m pytest -v
```

The documented verification was 117 passing tests on Python 3.12.10 using SQLite. MySQL 8.0 production compatibility was not verified.
