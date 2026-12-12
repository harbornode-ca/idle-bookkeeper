# IBK - Idle Bookkeeper

IBK takes client bank statements and cheque images, matches each transaction to a vendor and expense account, and exports the result to CSV. QuickBooks Desktop import and sync follow in later phases.

## Status

Version 0.1.0 (release candidate `rc-0.1.0`). Milestones M1 to M9 are complete: the core app is finished. the foundation, clients with accounts and expense accounts, vendors with aliases, and statement uploads with a background job queue. The interface has been reworked: the main page lists clients with add, archive, and open actions, and each client has an overview with summary cards and the upload section. Accounts, expense accounts, and vendors each have a table with add, edit, and archive dialogs. Uploaded statements are read: digital PDFs from their text, scanned pages through the configured OCR model. Each statement is reconciled against its printed totals and balances; mismatches are marked Needs review. Cheques are read from scanned pages and standalone images (payee, date, amount in numerals and words, cheque number, memo); backs are ignored, duplicates of statement debits are removed, and uncertain readings are flagged. Extracted transactions are then typed (Expense, Deposit, Receivable, Payment) by keyword rules and matched: vendors/expense accounts on expenses and customers/payment methods on receivables, by alias rules then embedding guesses. Review each statement from its Review page to correct matches, types, dates, descriptions, and amounts; corrections learn new vendor/customer aliases. Each client has a Statement settings page (button beside View statements on the client overview) holding payment, returns, deposit, and receivable keywords, deposit types, payment methods, and the client's HST/GST and PST tax rates. Review rows show type-specific fields and can be assigned taxes (None, an existing rate, or a new one added from the dropdown dialog); rows can also be multi-selected for bulk changes. Export a statement to CSV from its review page: all transactions export by type with statement-signed amounts, with dates in the configured format.

To use the app:
1. Open the main page and add a client.
2. Open the client and add a bank or credit account (Bank / Credit accounts card).
3. Upload statements from the Upload section on the client's overview. Several files can be dropped at once. The client needs an active account first.
4. Track progress on the Statements page. See `project-overview.md` for progress and `version-history.md` for changes.

## Planned Features (0.1.0)

- Clients, per-client accounts (bank or credit, with currency and last 4 digits), vendors, customers, and expense accounts. Each client gets a chart of expense accounts seeded from the CRA T2125 Part 4 categories. Records are archived, not deleted.
- Upload of bank statement PDFs (digital and scanned) and cheque images (single or several per page, single or batch).
- AI OCR, including handwriting, through an OpenAI-compatible API.
- Automatic detection of account type (`Bank` or `Credit`) and currency (default CAD), with per-statement overrides.
- Every transaction has a type (Expense, Deposit, Receivable, or Payment) identified by keyword rules on the client's Statement settings page, with a manual override on the review page. Matching assigns vendors/expense accounts to expenses and customers/payment methods to receivables by alias rules, then embeddings (65% floor); where no keyword rule decides a transaction's type, embeddings also guess the type from previous matchings.
- Review rows can be multi-selected for bulk date/type/tax/party changes, and dates, descriptions, and amounts can be corrected individually via edit dialogs.
- QuickBooks Desktop 2024 via IIF: import QB lists (chart of accounts, customers, vendors, payment methods, sales tax codes, tax items) into IBK with confirmed links, and export a statement's transactions to QB as a balanced IIF file (checks, credit-card charges/refunds, deposits, customer payments into Undeposited Funds, transfers) with tax-item splits. See the client's QuickBooks page.
- Accounts, vendors, customers, and expense accounts each show their linked QuickBooks record, and records without one are flagged "Not linked". The Edit dialog sets or clears the link from the matching records in an imported QuickBooks file (bank and credit accounts, vendors, customers, and expense accounts; typed names are not accepted). Several IBK records may point at the same QuickBooks record; the dropdown notes names already in use by other records. A statement's export section lists the unlinked records its transactions use before the IIF export. CSV export doesn't need these links.
- CSV export of **all** transactions with columns `Date, Type, Vendor, Exp Acc, Customer, Payment Method, Deposit Type, From Account, Acc Type, Amount, Subtotal, HST/GST, PST, Currency, Notes`.

## Export Rules

- All transactions export, by type. Amounts are statement-signed: on bank accounts debits are negative and credits positive (Expense −, Deposit/Receivable/Refund +); on credit accounts purchases are positive and credits negative (Expense +, Refund/Payment −).
- Payments (toward a card/line of credit) exist only on credit accounts and are identified by payment keyword rules (for example `PYMT`, `PAYMENT`, `THANK YOU`) with a manual override. Payment, returns, deposit, and receivable keywords are managed per client on the Statement settings page; removing a seeded keyword removes it for that client only.
- Bank deposits containing a returns keyword (seeded: `REFUND`, `RETURN`, `REIMBURS`, `REVERSAL`) are typed Expense (refunds). Credit credits that match no payment keyword are treated as refunds automatically. Bank credits matching a receivable keyword are Receivables; other bank credits are Deposits.
- Amount and Currency are in the account's currency. The merchant's original amount, currency, and reference numbers go in Notes.
- Taxes (Expense, Deposit, and Receivable rows; payments export untaxed): Subtotal is `Amount / (1 + HST/GST% + PST%)` using the rates assigned on the review page (None = 0%). The tax total is `Amount - Subtotal`, split between HST/GST and PST in proportion to their rates and rounded to the nearest penny so Subtotal + HST/GST + PST always equals Amount. Tax columns carry the same sign as Amount.
- QuickBooks IIF export uses QB tax items (purchase items for expenses, sales items for deposits) on the tax splits. Receivables export as a payment applied to the customer into Undeposited Funds (no invoice application; deposit and A/R application happen in QuickBooks). Exports require every QB account/entity used to be linked on the client's QuickBooks page, and already-exported transactions are flagged because QuickBooks IIF import does not de-duplicate.

## Requirements

- Python 3.11 or newer
- [uv](https://docs.astral.sh/uv/)
- An OpenAI-compatible API key (OpenRouter by default)

## Setup

```bash
uv sync
cp config.example.toml config.toml   # then edit config.toml
```

## Running

```bash
uv run ibk --config ./testing/config.toml
```

If `--config` is omitted, IBK reads `./config.toml`. The web app then runs at `http://127.0.0.1:8888`. Check it with `http://127.0.0.1:8888/health`.

On startup, IBK creates the database directory, the upload directory, and the SQLite database, and applies any pending migrations.

## Configuration

Settings live in `config.toml` (never committed). See `config.example.toml`.

| Key | Default | Description |
|---|---|---|
| `database-dir` | required | Directory holding the SQLite database (`ibk.db`) |
| `upload-dir` | required | Directory for uploaded statements and cheque images |
| `date-format` | `YYYY-MM-DD` | Export date format: `YYYY-MM-DD` or `DD-MM-YYYY` |
| `host` | `127.0.0.1` | Address the web server binds to |
| `port` | `8888` | Port the web server listens on |
| `max-upload-mb` | `50` | Largest accepted upload, in MB (1–500) |
| `openai-compatible` | `true` | Use the OpenAI-compatible API client |
| `anthropic-compatible` | `false` | Reserved for future use |
| `api-endpoint` | `https://openrouter.ai/api/v1` | API base URL |
| `api-key` | `""` | API key |
| `ocr-model` | `""` | Vision model used for OCR |
| `embedding-model` | `""` | Embedding model used for matching |

## Development

```bash
uv run pytest
```

## Docker

Run with Docker Compose, using the image published to GitHub Container Registry (`ghcr.io/harbornode-ca/idle-bookkeeper`). The `compose.yaml` file in the repo root pins the image tag (`v0.2.3`); bump that tag when you move to a newer release.

Inside Docker, set `host = "0.0.0.0"` so the published port can reach the app, and point the database and uploads at `/data`:

```toml
[general]
database-dir = "/data/db"
upload-dir = "/data/uploads"
host = "0.0.0.0"
port = 8888
```

```bash
docker compose up -d
```

Compose mounts `./config.toml` read-only at `/config/config.toml` and keeps the database and uploads in the named volume `ibk-data`. Then open `http://127.0.0.1:8888` (bound to `127.0.0.1` on the host). Stop it with `docker compose down`.

The image is published by GitHub Actions when a `v*.*.*` or `rc-*` tag is pushed, so a new release needs a tag push to appear on GHCR. To build and run locally instead:

```bash
docker build -t ibk:0.2.3 .
docker run -d --name ibk \
  -p 127.0.0.1:8888:8888 \
  -v ./config.toml:/config/config.toml:ro \
  -v ibk-data:/data \
  ibk:0.2.2
```

Without Docker, run `uv run ibk --config ./config.toml` and bind to `127.0.0.1` as in `config.example.toml`.
