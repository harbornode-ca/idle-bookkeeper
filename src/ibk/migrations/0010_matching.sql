ALTER TABLE transactions ADD COLUMN vendor_id INTEGER REFERENCES vendors (id);
ALTER TABLE transactions ADD COLUMN expense_account_id INTEGER REFERENCES expense_accounts (id);
ALTER TABLE transactions ADD COLUMN vendor_source TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN expense_source TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN match_score REAL;
ALTER TABLE transactions ADD COLUMN excluded INTEGER NOT NULL DEFAULT 0 CHECK (excluded IN (0, 1));
ALTER TABLE transactions ADD COLUMN exclude_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN match_notes TEXT NOT NULL DEFAULT '';

CREATE TABLE payment_keywords (
    id INTEGER PRIMARY KEY,
    client_id INTEGER REFERENCES clients (id),
    keyword TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX payment_keywords_unique
    ON payment_keywords (COALESCE (client_id, -1), keyword);

INSERT INTO payment_keywords (keyword) VALUES
    ('PYMT'),
    ('PAYMENT'),
    ('THANK YOU'),
    ('MONEY ACCOUNT'),
    ('TFR-TO'),
    ('TRANSFER TO');

CREATE TABLE embeddings (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    kind TEXT NOT NULL CHECK (kind IN ('vendor', 'expense_account')),
    ref_id INTEGER NOT NULL,
    model TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    vector BLOB NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    UNIQUE (kind, ref_id, model)
);
