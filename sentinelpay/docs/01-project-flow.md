# SentinelPay Project Flow

## Purpose and scope

This document describes the current browser-to-server flow in SentinelPay, from signing in through signing out. SentinelPay is a Django demonstration application: its account data is synthetic and payments use a deterministic local simulator. It does not connect to a bank or move real money.

## Application entry points

- Django starts through `manage.py` and loads settings from `sentinelpay/settings.py`.
- `sentinelpay/urls.py` routes the sign-in and sign-out endpoints, the customer overview, Django administration, and payment routes.
- Most customer pages require an authenticated Django user. Fraud operations additionally require a staff/superuser account or membership in the `Fraud Analysts` group.
- Django templates under `templates/` render the pages; `static/css/site.css` supplies the shared styles and CSS-only animations.

## End-to-end user journey

### 1. Open the application

The visitor opens `/`. The dashboard view is protected by Django's `login_required` decorator. If no authenticated session exists, Django redirects the visitor to `/login/`.

### 2. Sign in

The sign-in page uses Django's built-in `LoginView` with the SentinelPay login template. The browser submits the username and password over a CSRF-protected POST. Django checks the credentials and creates an authenticated session. Successful sign-in redirects to the configured dashboard (`LOGIN_REDIRECT_URL`); invalid credentials return the sign-in page with an error.

The sign-in page links to `/register/` for new customers. Registration collects a username, name, email, and password; in one database transaction it creates a Django user, linked customer profile, synthetic active INR savings account, and a one-time INR 500,000.00 `SYSTEM CREDIT` transaction with description `Initial Account Credit`. Refreshing or logging in does not repeat the credit, and existing accounts are not modified. This does not open or link a real bank account or represent real funds. Email verification and self-service password reset are not available.

### 3. View the customer overview

The dashboard queries only records associated with the signed-in customer:

- Their own customer profile, bank accounts, and available/ledger balances.
- Their payment counts, monthly successful spend, six-month payment activity, and recent transactions.
- A count of payments requiring attention.

Customer numbers are generated synthetic references. Name, email, phone, date of birth, and address are displayed from profile data only; missing values remain “Not provided.” KYC defaults to “Details not provided” and customer risk to “Not assessed.” The charts are rendered from database results and are not an independent source of transaction data. Account references are masked in the customer-facing view.

### 4. Edit customer details

The customer opens `/profile/` from the workspace navigation. The form allows the signed-in customer to update their name, email, Indian mobile number, date of birth, and address. The server validates the mobile format and rejects a future date of birth. A successful save updates the linked customer profile and the corresponding Django user name/email fields. KYC and risk classifications are system-managed and cannot be set from the customer form. Aadhaar and PAN are not collected.

### Manage beneficiaries

At `/beneficiaries/`, a signed-in customer can add, search, edit, and remove their own external bank beneficiaries or add another SentinelPay customer's account after internal verification. The server scopes every management query to the authenticated user; removing a beneficiary deactivates it so existing transaction history remains intact. External account numbers are accepted only in the supported 9–18 digit range, confirmed on entry, encrypted with Fernet, and duplicate-checked with a keyed fingerprint. The UI displays only the last four digits. External IFSC codes are format-validated and account type and nickname are optional. External entries remain `NOT_VERIFIED`; internal accounts are matched against an existing active SentinelPay account and are marked verified internally, not by a bank.

The payment form links to beneficiary creation and returns to the payment form with the new beneficiary selected. The selector can be searched by visible name, bank, IFSC, or masked last four digits. Project-wide synthetic merchant beneficiaries remain selectable but are read-only to customers. The `NOT_VERIFIED` status reports that no bank verification occurred; external saved details can be used only in the isolated demo simulator.

SentinelPay customer beneficiaries reference the recipient's existing account record. They appear in the payment selector and are processed as internal demo transfers; no account details are recreated or sent to an external bank.

### 5. Start a payment

The customer opens `/payments/new/`. The form offers:

- Source accounts owned by that customer.
- That customer's saved beneficiaries and project-wide merchant beneficiaries.
- A link to add a new saved beneficiary and return with it selected.
- A positive decimal amount and one of the configured simulator routes.
- An optional one-time manual bank detail entry, retained only for the review flow.
- A generated idempotency key retained as a hidden form field.

Django validates the submitted values against server-side form fields and querysets. Only active accounts and active eligible beneficiaries are offered; the service checks these conditions again at confirmation. Another customer's private account or beneficiary is not an eligible choice. A valid form does not create or debit a payment: it stores a short-lived payment draft in the customer's session and redirects to review.

The one-time manual bank detail path is not a saved-beneficiary substitute: details are validated and masked for review but never persisted or sent to the simulator. Use beneficiary management to save an encrypted recipient.

### 6. Review the payment

At `/payments/review/`, the server reconstructs and validates the form from the session draft. If the saved details are missing or no longer valid, the draft is removed and the customer is asked to restart. The review shows the amount, source account, recipient, masked beneficiary destination when present, and the route. External bank beneficiaries use the selected deterministic simulator route, so the selected success, decline, timeout, or error outcome is honored. Internal customer beneficiaries settle directly between SentinelPay accounts after fraud approval.

The customer may edit the details, cancel, or confirm. Cancelling removes the draft without creating a payment. Confirming sends a CSRF-protected POST. The review page does not decide the fraud result or payment outcome.

### 7. Server-side processing and fraud evaluation

On confirmation, `payments.views.payment_review` calls `payments.services.create_payment`. The service performs the authoritative checks and processing:

1. Validates the amount and configured merchant code.
2. Creates a request fingerprint and checks the customer's idempotency key. An identical retry returns the original payment; a different request using the same key is rejected.
3. Within a database transaction, looks up the source account while verifying ownership.
4. Looks up the beneficiary while allowing only the customer's own or project-wide beneficiary.
5. Preserves the selected simulator route for merchant and external bank payments. Internal SentinelPay beneficiaries use the internal transfer route and are checked against the recipient's active account and matching currency.
6. Checks the available account balance.
7. Builds a fraud context from persisted payment history, the beneficiary creation time, amount, and local time.
8. Calls the existing deterministic rules engine in `fraud_engine/engine.py`.
9. Persists the payment with the evaluated score, decision, every rule outcome and explanation, and ruleset version, and appends processing events through the audit service.

The eight rule results and the decision thresholds are documented in the project README. They are educational rule points, not calibrated fraud probabilities. Rules that lack required data are marked not evaluated and add no points. Device and IP-country rules remain unevaluated because the application does not collect those signals.

### 8. Apply the fraud decision and simulator outcome

The backend enforces the result before submission:

- `DECLINE` becomes `REJECTED`; no simulator request or ledger debit is made.
- `REVIEW` and `STEP_UP` become `HELD_FOR_REVIEW`; no debit is made and a fraud case is created. The step-up challenge flow is not implemented.
- An approved external payment becomes `SUBMITTED` and is passed to `payments.gateway.SimulatedGateway`. An approved internal SentinelPay transfer bypasses the external simulator and posts both account sides atomically.

| Simulator route | Recorded outcome | Debit behavior |
| --- | --- | --- |
| `SIM-GROCERY` | `SUCCEEDED` | A ledger debit is posted once if the balance update succeeds. |
| `SIM-DECLINE` | `FAILED` | No debit. |
| `SIM-TIMEOUT` | `UNKNOWN` | No debit; no automatic retry or reconciliation workflow. |
| `SIM-ERROR` | `FAILED` | No debit. |
| Internal SentinelPay transfer | `SUCCEEDED` | Sender debit and recipient credit are posted atomically with matching ledger entries. |

All status changes use the state transition function in `payments/states.py`. In the same database transaction, the service creates a `banking_transaction` record tied to the payment, source account, and optional beneficiary. Its status and risk score copy the actual persisted payment result. A successful external simulator result decrements the source available and ledger balances and creates a ledger debit; non-success outcomes do not change either balance. An approved internal transfer updates both accounts and creates a debit and credit ledger entry under the same payment; a recipient-side transaction record shares the payment reference in its description. A timeout remains an unresolved gateway outcome with no debit; the local processing attempt still records its completion timestamp and elapsed duration.

### 9. View the result

After processing, the browser is redirected to the payment receipt identified by a unique public reference. The receipt is scoped to the signed-in customer and displays the persisted payment status and transaction reference, amount, account, recipient, fraud score and decision, triggered rules, recorded audit timeline, and any ledger entry. The dashboard and transaction history show the same persisted transaction reference and result. The dashboard requests the latest transaction rows from `/api/transactions/recent/` every 5 seconds by default; `TRANSACTION_MONITOR_POLL_INTERVAL_MS` configures the interval. An API error leaves the last rendered rows visible and reports that refresh failed.

The timeline is read from stored audit events. Its animation is a presentation effect; it does not imply that the transaction is still processing. The risk meter uses the stored score rather than inventing a new value.

### 10. Review fraud cases (authorized users only)

Staff, superusers, and members of the `Fraud Analysts` group can open `/payments/fraud/`, `/payments/fraud/transactions/<id>/`, and `/payments/fraud/cases/<id>/`. The monitoring page aggregates persisted banking transaction and payment records, highlights flagged activity, and supports server-side outcome filters. Opening transaction details and updating a case are appended to the audit log; case updates record the reviewer, old and new statuses, note, timestamp, and payment correlation ID.

Superusers can open the account-credit tool from Django Admin or the workspace sidebar. It credits the selected active customer account atomically, records an `ADMIN CREDIT` transaction, and stores the acting superuser in the append-only audit event. Account credits are simulated and are not real transfers.

Customer users who do not meet the server-side permission check receive HTTP 403 even if they manually enter a fraud route.

### 11. Sign out

The shared navigation submits a CSRF-protected POST to `/logout/`. Django's built-in `LogoutView` ends the authenticated session and redirects according to Django's logout behavior. The user must sign in again to access protected pages.

## Data and configuration flow

- SQLite is the default database, stored at the project root as `db.sqlite3`.
- Setting `DB_ENGINE=mysql` switches settings to the configured MySQL environment variables. The optional `.env` file is loaded for local configuration.
- Credentials and settings are read from process environment variables or the git-ignored `.env` file. `.env.example` contains placeholders only.
- `BANK_DETAILS_ENCRYPTION_KEY` must be configured before migrating legacy numeric beneficiary references or saving bank beneficiaries. Keep it private, persistent, and backed up; a shared database requires the same key on every application instance.
- Setting `DB_ENGINE=mysql` and `DB_NAME=mybank` selects the configured MyBank database. Its local schema was inspected read-only; migrations and import have not yet been applied. The local `.env` file is loaded by Django and must contain a dedicated application user's credentials, not the MySQL root password.
- Before applying Django migrations to MyBank, a verified backup is required and `prepare_mybank` archives conflicting manually-created `auth_*` and `django_*` tables without changing the four source banking tables.
- `import_mybank_legacy` imports source customers, accounts, beneficiaries, and historical transactions into Django-managed records. Numeric beneficiary account references are encrypted at import; imported customer users have unusable passwords until an administrator provisions them; imported history does not recalculate account balances.
- Banking migration 0009 encrypts numeric legacy beneficiary references and makes duplicate active personal bank beneficiaries unique per owner. The migration is intentionally irreversible because reverting to the old schema would restore plaintext bank account numbers.
- `python manage.py migrate` applies schema migrations. This document does not imply that a migration has already been applied to a particular local database.
- The banking schema migration backfills customer profiles from names/emails already stored in Django users and transaction records from existing payments. It preserves the existing available balance and initializes ledger balance to that value as a cutover snapshot; it cannot reconstruct historical opening balances or ledger balances.
- Payment processing creates a transaction row at initiation within the existing database transaction. The service records timezone-aware creation/completion timestamps and measures elapsed time with a monotonic timer. Status transitions and fraud decisions are append-only audit events correlated to the payment reference. Legacy records have no reconstructed processing duration.
- The legacy MyBank `transactions` table links through `account_id`; customer ownership is resolved via its `accounts.customer_id`. Django's separate `banking_transaction.account_id` foreign key points at SentinelPay's bank account, whose owner is a Django user. The import process preserves the source relation and does not add a customer column to the MyBank table.

## Current flow limitations

- Payments are simulated; no real payment network or provider is contacted.
- There is no email verification, self-service password reset, customer control of KYC/risk classifications, server-push transaction updates, or external fraud API. Dashboard live monitoring uses configurable polling.
- Unknown gateway outcomes remain unresolved until a future reconciliation feature exists.
- Payment limits, fees, and step-up authentication are not implemented. One-time manual bank details remain review-only; saved bank beneficiaries can be processed through the isolated demo route.
