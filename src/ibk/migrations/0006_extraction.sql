CREATE TABLE statement_periods (
    id INTEGER PRIMARY KEY,
    statement_id INTEGER NOT NULL REFERENCES statements (id),
    position INTEGER NOT NULL,
    period_start TEXT,
    period_end TEXT,
    opening_cents INTEGER,
    closing_cents INTEGER,
    debit_count INTEGER,
    debit_total_cents INTEGER,
    credit_count INTEGER,
    credit_total_cents INTEGER,
    source TEXT NOT NULL,
    reconciled INTEGER NOT NULL DEFAULT 0 CHECK (reconciled IN (0, 1)),
    reconcile_message TEXT NOT NULL DEFAULT ''
);

CREATE TABLE transactions (
    id INTEGER PRIMARY KEY,
    period_id INTEGER NOT NULL REFERENCES statement_periods (id),
    statement_id INTEGER NOT NULL REFERENCES statements (id),
    txn_date TEXT NOT NULL,
    description TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('debit', 'credit')),
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    balance_cents INTEGER,
    cheque_no TEXT NOT NULL DEFAULT '',
    reference TEXT NOT NULL DEFAULT '',
    page_no INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX transactions_statement ON transactions (statement_id);

CREATE TABLE extraction_pages (
    id INTEGER PRIMARY KEY,
    statement_id INTEGER NOT NULL REFERENCES statements (id),
    page_no INTEGER NOT NULL,
    source TEXT NOT NULL,
    page_type TEXT NOT NULL,
    raw TEXT NOT NULL DEFAULT ''
);

INSERT INTO jobs (statement_id, kind, status)
    SELECT id, 'process_statement', 'queued' FROM statements WHERE status = 'ready_for_extraction';

UPDATE statements SET status = 'uploaded' WHERE status = 'ready_for_extraction';
