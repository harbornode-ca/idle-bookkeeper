CREATE TABLE vendors (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    name TEXT NOT NULL,
    default_expense_account_id INTEGER REFERENCES expense_accounts (id),
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX vendors_active_name ON vendors (client_id, name COLLATE NOCASE) WHERE archived = 0;

CREATE TABLE vendor_aliases (
    id INTEGER PRIMARY KEY,
    vendor_id INTEGER NOT NULL REFERENCES vendors (id),
    client_id INTEGER NOT NULL REFERENCES clients (id),
    alias TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX vendor_aliases_per_client ON vendor_aliases (client_id, alias);
