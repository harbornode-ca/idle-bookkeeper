# AGENTS.md

## Project

**IBK (Idle Bookkeeper)**: takes client bank statements and cheque images, matches transactions to vendors and expense accounts, and exports them to CSV and, in later phases, QuickBooks Desktop and QuickBooks Online.

- Users: single user with no login in 0.x. Multi-user with login and roles is planned for 1.0.
- Clients are Canadian. Default currency is CAD.

## Stack

- Language: Python, managed with uv
- Web: FastAPI with Jinja2 templates, HTMX for partial updates
- Database: SQLite with migrations
- Config: TOML (`config.toml`)
- OCR and matching: OpenAI-compatible API via OpenRouter (vision OCR, embeddings)
- Packaging: Docker image built by GitHub Actions and published to GitHub Container Registry
- QuickBooks Desktop: 2024 Accountant Edition, Windows SDK (qbXML, Web Connector), IIF as fallback export

## Key Rules

- **Accounts** are per client: a bank or credit account with a name, type, currency (default CAD), and last 4 digits. Each statement belongs to one account.
- **Acc Type** is `Bank` or `Credit` (credit card or line of credit). It comes from the account. Auto-detection is the default when a statement is uploaded, and the user can override it.
- **Transaction types:** every transaction is an Expense, Receivable, or Payment. Non-excluded transactions export; review rows can be excluded manually (Exclude Trn) and are greyed out, uncounted, and left out of both exports (the CSV export has a checkbox to include them). Payments exist only on credit accounts (identified by payment keyword rules, for example `PYMT`, `PAYMENT`, `THANK YOU`, `MONEY ACCOUNT`, with a manual override). Payment, returns, and receivable keywords are per-client lists managed on the client's Statement settings page; removing a seeded keyword suppresses it for that client only. Bank credits matching a returns keyword are Expenses (refunds); other bank credits default to Receivable for review and are excluded at reconciliation when they are not customer payments. credit credits matching no payment keyword are treated as refunds automatically. Manual type changes are preserved on rematch.
- **Amount sign:** statement-signed amounts for every type. Bank: debits negative, credits positive (Expense −, Receivable/Refund +). Credit: purchases positive, credits negative (Expense +, Refund/Payment −).
- **Amount and Currency** are in the account's currency, not the merchant's. The merchant's original amount and currency, plus auth#, ref#, and similar identifiers, go in **Notes**.
- **Taxes:** Expense and Receivable transactions can carry an HST/GST tax from the client's per-client rate list (managed on Statement settings; archived rates keep existing assignments); Payments export untaxed. Export splits Amount into Subtotal (Amount / (1 + HST/GST%)) plus HST/GST as the remainder, penny-exact so the parts sum to Amount, with the sign of Amount. PST is a possible future feature, not in the app.
- **CSV columns:** `Date, Type, Vendor, Exp Acc, Customer, Payment Method, From Account, Acc Type, Amount, Subtotal, HST/GST, Currency, Notes`
- **Date format** comes from `date-format` in `config.toml`: `YYYY-MM-DD` (default) or `DD-MM-YYYY`. Input date format is per client, auto-detected by default.
- **Statement dates** are `dd/mm` with no year. The year is inferred from the statement date.
- **Reconciliation:** parsed purchases and payments must match the statement summary totals. Mismatches are flagged, not exported.
- **Expense accounts** are per client, seeded from CRA T2125 categories and editable.
- **Currency** defaults to CAD. It's read from the document when present, and can be overridden per account or statement.
- **Cheques** can be single or several per page, as standalone uploads or pages inside a statement PDF. Each cheque front becomes one transaction; backs are ignored. The amount in words is cross-checked against the numerals, and unreadable fields are flagged for review.
- **Matching** precedence: manual assignment, then alias/name rules, then embedding guesses. Vendors/expense accounts are matched on Expenses; customers/payment methods on Receivables (customers are per-client records with aliases, managed from the client overview card). Payment methods also auto-assign from per-item keywords managed on Statement settings, where they also map to QuickBooks payment methods (flagged when unmapped; creating one needs no mapping because CSV export does not). Embedding guesses require at least 65% confidence; below that the field stays blank. Embedding candidates are names and aliases plus descriptions from previous matchings on other statements, with previous manual matchings taking precedence over any name/alias/other-history match at or over the floor. Transaction type is also embedding-guessed from previous matchings' types (manual first, then type labels) only where no keyword/manual rule decided the type and more than one type is allowed for the row. Manual corrections learn the description as a vendor/customer alias and are never overwritten by a rematch. Low-score guesses and possible refunds are flagged for review, not silently accepted.
- **QuickBooks:** Desktop 2024 via IIF is the primary QB channel. QB lists are imported into IBK (accounts, vendors, customers, payment methods) and linked per client (`qb_links`); QB's IIF export is lists-only. Transactions flow IBK → QB as balanced IIF (`TRNS`/`SPL`/`ENDTRNS`) per statement: debit expenses as vendor purchases — a BILL to the vendor (expense split at the subtotal; HST/GST as an input tax credit split on the HST/GST account under the tax vendor referencing the QuickBooks purchase tax item) paid by a BILLPMT from the statement account carrying the transaction's payment method mapped to QB (selected on the expense row; required for debit expenses) and a BILL link — because QuickBooks does not support sales tax items on CREDIT CARD/CHECK splits. Refunds stay DEPOSIT/CCARD REFUND with a plain reversed tax split. Receivable as a PAYMENT into Undeposited Funds applied to the customer (no invoice/A/R records worked in IBK; depositing and A/R application happen in QB), Payment as TRANSFER from the From Account. Purchase tax items import as selectable IBK taxes named "<item> (QB)" (created by default when no rate-matching tax exists); existing taxes assign to an item only at the same rate, shown and set on Statement settings. The SPL header carries no TAXCODE column. The QB date format defaults to YYYY-MM-DD and is auto-detected from imported IIF dates when unambiguous (a component over 12). Receivables export gross to A/R (their taxes stay in the CSV only). Deposits are a possible future feature, not in the app. Exports require links for every QB account/entity used and mark transactions exported (QB IIF import does not de-duplicate).
- **Running the app:** `uv run ibk --config ./testing/config.toml`. Default host `127.0.0.1`, port `8888`.
- Never commit real config files, uploads, or databases. `testing/` holds the test database and dev config.

## Project Files

- `README.md`: app overview, functionality, and implementation
- `project-overview.md`: overview for humans and AI covering code, implementation, and progress
- `project-outline.md`: original project outline
- `feedback.md`: user feedback
- `version-history.md`: change history by version
- `testing/`: test database and development config
- `.gitignore`: must include `project-outline.md`, `project-overview.md`, `feedback.md`, `version-history.md`, and `testing/`

## Versioning

`MAJOR.MINOR.PATCH` (for example, 1.0.2). The version lives in `pyproject.toml` and `src/ibk/__init__.py`, and both must match.

- The version is **not** changed for ordinary changes. Completed changes are committed and pushed to git as-is, at the current version.
- The version changes only when the user instructs a release. At that point, bump the patch version by 1 (or the instructed version) in the same commit, update `pyproject.toml`, `src/ibk/__init__.py`, and the `compose.yaml` image tag together, tag `vX.Y.Z`, push the branch and tag, and build/publish the Docker image with the new version. Otherwise leave the Docker image alone: no tag and no image rebuild.
- Exception: the core-app release (M9) was version `0.1.0`, tagged `rc-0.1.0`, not the next patch number.
- `version-history.md` gets a heading for each released version, with the changes since the previous release under it.

## Phases

1. **0.1.0:** core app (clients, vendors, expense accounts, upload, OCR, matching, CSV export)
2. **0.2.0:** review additions (add vendor/expense from dropdowns, bank refund classification)
3. **0.3.0:** QuickBooks Desktop via IIF — lists import into IBK and transaction export to QB (implemented unreleased; qbXML read queries deferred)
4. **0.4.0:** two-way QuickBooks Desktop sync (qbXML/Web Connector)
5. **0.5.0:** QuickBooks Online API
6. **Refinement and 1.0:** feedback-driven changes, then multi-user with login

## Workflow

Every change follows four steps, in order:

1. **Plan:** state what will change and why, and check it against this file and `project-outline.md`.
2. **Implement:** make the smallest change that meets the plan, matching the existing structure, naming, and style.
3. **Test:** run the test suite (`pytest` via uv) and add or update tests for the change. Don't move on while tests fail.
4. **Review:** check the diff for correctness, security (especially secrets and uploaded files), and consistency with the rules above. Fix issues before finishing.

## Documentation

Documentation is updated after every change, in the same work session:

- `README.md` when functionality, setup, or configuration changes
- `project-overview.md` when code structure or progress changes
- `version-history.md` for every user-visible change, under the current version
- `config.toml` sample in the README when config options change

A change isn't done until its documentation is updated.

## Questions and Research

- If unsure about requirements, behaviour, or a technical choice, ask the user before proceeding rather than guessing.
- Suggestions are welcome. Point out risks, better approaches, or gaps in the outline, and let the user decide.
- Web search is available for research, such as checking library versions, QuickBooks SDK details, OpenRouter model IDs, and CRA categories. Verify facts that may have changed rather than relying on memory.
