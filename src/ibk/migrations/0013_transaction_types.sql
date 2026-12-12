CREATE TABLE customers (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    name TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX customers_active_name ON customers (client_id, name COLLATE NOCASE) WHERE archived = 0;

CREATE TABLE customer_aliases (
    id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers (id),
    client_id INTEGER NOT NULL REFERENCES clients (id),
    alias TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX customer_aliases_per_client ON customer_aliases (client_id, alias);

CREATE TABLE deposit_types (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    name TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX deposit_types_active_name ON deposit_types (client_id, name COLLATE NOCASE) WHERE archived = 0;

CREATE TABLE payment_methods (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    name TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX payment_methods_active_name ON payment_methods (client_id, name COLLATE NOCASE) WHERE archived = 0;

CREATE TABLE deposit_type_keywords (
    id INTEGER PRIMARY KEY,
    deposit_type_id INTEGER NOT NULL REFERENCES deposit_types (id),
    client_id INTEGER NOT NULL REFERENCES clients (id),
    keyword TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (deposit_type_id, keyword)
);

CREATE TABLE payment_method_keywords (
    id INTEGER PRIMARY KEY,
    payment_method_id INTEGER NOT NULL REFERENCES payment_methods (id),
    client_id INTEGER NOT NULL REFERENCES clients (id),
    keyword TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (payment_method_id, keyword)
);

CREATE TABLE deposit_keywords (
    id INTEGER PRIMARY KEY,
    client_id INTEGER REFERENCES clients (id),
    keyword TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX deposit_keywords_unique
    ON deposit_keywords (COALESCE (client_id, -1), keyword);

CREATE TABLE receivable_keywords (
    id INTEGER PRIMARY KEY,
    client_id INTEGER REFERENCES clients (id),
    keyword TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX receivable_keywords_unique
    ON receivable_keywords (COALESCE (client_id, -1), keyword);

CREATE TABLE suppressed_keywords_new (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    kind TEXT NOT NULL CHECK (kind IN ('payment', 'return', 'deposit', 'receivable')),
    keyword TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

INSERT INTO suppressed_keywords_new (id, client_id, kind, keyword, created_at)
    SELECT id, client_id, kind, keyword, created_at FROM suppressed_keywords;

DROP TABLE suppressed_keywords;
ALTER TABLE suppressed_keywords_new RENAME TO suppressed_keywords;

CREATE UNIQUE INDEX suppressed_keywords_unique
    ON suppressed_keywords (client_id, kind, keyword);

ALTER TABLE transactions ADD COLUMN txn_type TEXT NOT NULL DEFAULT 'expense'
    CHECK (txn_type IN ('expense', 'deposit', 'receivable', 'payment'));
ALTER TABLE transactions ADD COLUMN txn_type_source TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN customer_id INTEGER REFERENCES customers (id);
ALTER TABLE transactions ADD COLUMN customer_source TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN customer_score REAL;
ALTER TABLE transactions ADD COLUMN payment_method_id INTEGER REFERENCES payment_methods (id);
ALTER TABLE transactions ADD COLUMN payment_method_source TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN payment_method_score REAL;
ALTER TABLE transactions ADD COLUMN deposit_type_id INTEGER REFERENCES deposit_types (id);
ALTER TABLE transactions ADD COLUMN deposit_type_source TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN deposit_type_score REAL;
ALTER TABLE transactions ADD COLUMN from_account_id INTEGER REFERENCES accounts (id);
ALTER TABLE transactions ADD COLUMN from_account_source TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN expense_score REAL;

UPDATE transactions SET
    txn_type = CASE
        WHEN a.account_type = 'Credit' AND transactions.direction = 'credit'
            AND transactions.exclude_reason = 'payment_keyword' THEN 'payment'
        WHEN a.account_type = 'Bank' AND transactions.direction = 'credit'
            AND transactions.excluded = 1 AND transactions.exclude_reason = 'deposit' THEN 'deposit'
        ELSE 'expense'
    END,
    txn_type_source = CASE
        WHEN transactions.exclude_reason = 'manual_include' THEN 'manual'
        ELSE ''
    END,
    excluded = 0,
    exclude_reason = ''
FROM statements s
JOIN accounts a ON a.id = s.account_id
WHERE s.id = transactions.statement_id;

CREATE TABLE embeddings_new (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    kind TEXT NOT NULL CHECK (kind IN ('vendor', 'expense_account', 'customer', 'payment_method')),
    ref_id INTEGER NOT NULL,
    model TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    vector BLOB NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    UNIQUE (kind, ref_id, model)
);

INSERT INTO embeddings_new (id, client_id, kind, ref_id, model, dimensions, vector, text)
    SELECT id, client_id, kind, ref_id, model, dimensions, vector, text FROM embeddings;

DROP TABLE embeddings;
ALTER TABLE embeddings_new RENAME TO embeddings;

INSERT INTO deposit_types (client_id, name)
SELECT c.id, v.name FROM clients c
JOIN (
    SELECT 'Payroll' AS name UNION ALL SELECT 'Interest'
    UNION ALL SELECT 'Transfer In' UNION ALL SELECT 'Other Income'
) AS v;

INSERT INTO payment_methods (client_id, name)
SELECT c.id, v.name FROM clients c
JOIN (
    SELECT 'Cash' AS name UNION ALL SELECT 'Cheque'
    UNION ALL SELECT 'E-Transfer' UNION ALL SELECT 'Credit Card'
    UNION ALL SELECT 'Direct Deposit' UNION ALL SELECT 'Other'
) AS v;
