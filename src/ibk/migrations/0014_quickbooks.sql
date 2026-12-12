CREATE TABLE qb_links (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    entity_kind TEXT NOT NULL CHECK (entity_kind IN (
        'expense_account', 'account', 'vendor', 'customer', 'payment_method',
        'deposit_type', 'tax', 'tax_item', 'class', 'tax_code', 'special'
    )),
    entity_id INTEGER,
    qb_name TEXT NOT NULL,
    qb_refnum TEXT NOT NULL DEFAULT '',
    qb_type TEXT NOT NULL DEFAULT '',
    qb_number TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX qb_links_entity_unique
    ON qb_links (client_id, entity_kind, COALESCE(entity_id, -1), role);
CREATE UNIQUE INDEX qb_links_qb_name_unique
    ON qb_links (client_id, entity_kind, qb_name COLLATE NOCASE, role);

CREATE TABLE qb_settings (
    client_id INTEGER PRIMARY KEY REFERENCES clients (id),
    date_format TEXT NOT NULL DEFAULT 'MM/DD/YYYY'
        CHECK (date_format IN ('MM/DD/YYYY', 'DD/MM/YYYY', 'YYYY-MM-DD'))
);

CREATE TABLE qb_imports (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'applied')),
    created_count INTEGER NOT NULL DEFAULT 0,
    linked_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    applied_at TEXT
);

CREATE TABLE qb_exports (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    statement_id INTEGER REFERENCES statements (id),
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX qb_exports_statement ON qb_exports (statement_id);

ALTER TABLE transactions ADD COLUMN qb_exported_at TEXT;
ALTER TABLE transactions ADD COLUMN qb_batch_id INTEGER REFERENCES qb_exports (id);
