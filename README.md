# IBK - Idle Bookkeeper

IBK takes client bank statements and cheque images, matches each transaction to a vendor and expense account, and exports the result to CSV. QuickBooks Desktop import and sync follow in later phases.

## Status

Version 0.0.1: project scaffold only. No application features are implemented yet. See `project-overview.md` for progress and `version-history.md` for changes.

## Planned Features (0.1.0)

- Clients, vendors, and expense accounts (add, edit, remove). Each client gets a chart of expense accounts seeded from CRA T2125 categories.
- Upload of bank statement PDFs (digital and scanned) and cheque images (single or several per page, single or batch).
- AI OCR, including handwriting, through an OpenAI-compatible API.
- Automatic detection of account type (`Bank` or `Credit`) and currency (default CAD).
- Matching of transactions to vendors and expense accounts by alias rules, then embeddings.
- CSV export with columns `Date, Vendor, Exp Acc, Acc Type, Amount, Currency`.

## Export Rules

- Bank payments export as positive amounts. Bank deposits are excluded.
- Credit (credit card or line of credit) rows are multiplied by -1, so purchases are negative and refunds positive.
- Card and line-of-credit payments are excluded as transfers.

## Requirements

- Python 3.11 or newer
- [uv](https://docs.astral.sh/uv/)
- An OpenAI-compatible API key (OpenRouter by default)

## Setup

```bash
uv sync
cp config.example.toml config.toml   # then edit config.toml
```

## Configuration

Settings live in `config.toml` (never committed). See `config.example.toml`.

| Key | Description |
|---|---|
| `database-dir` | Directory holding the SQLite database |
| `upload-dir` | Directory for uploaded statements and cheque images |
| `date-format` | `YYYY-MM-DD` (default) or `DD-MM-YYYY` |
| `openai-compatible` | Use the OpenAI-compatible API client |
| `anthropic-compatible` | Reserved for future use |
| `api-endpoint` | API base URL |
| `api-key` | API key |
| `ocr-model` | Vision model used for OCR |
| `embedding-model` | Embedding model used for matching |

## Development

```bash
uv run pytest
```

## Docker

Docker image support is planned for 0.1.0 and will be published to GitHub Container Registry by GitHub Actions.
