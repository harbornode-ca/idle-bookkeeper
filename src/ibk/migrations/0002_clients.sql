CREATE TABLE clients (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    date_input_format TEXT NOT NULL DEFAULT 'auto'
        CHECK (date_input_format IN ('auto', 'DD/MM', 'MM/DD')),
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX clients_active_name ON clients (name COLLATE NOCASE) WHERE archived = 0;

CREATE TABLE accounts (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    name TEXT NOT NULL,
    account_type TEXT NOT NULL CHECK (account_type IN ('Bank', 'Credit')),
    currency TEXT NOT NULL DEFAULT 'CAD' CHECK (length(currency) = 3),
    last4 TEXT NOT NULL CHECK (length(last4) = 4),
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX accounts_active_name ON accounts (client_id, name COLLATE NOCASE) WHERE archived = 0;

CREATE TABLE expense_accounts (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    name TEXT NOT NULL,
    t2125_line TEXT,
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX expense_accounts_active_name ON expense_accounts (client_id, name COLLATE NOCASE) WHERE archived = 0;
