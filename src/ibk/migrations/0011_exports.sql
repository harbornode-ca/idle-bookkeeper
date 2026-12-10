CREATE TABLE exports (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    statement_id INTEGER NOT NULL REFERENCES statements (id),
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    excluded_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX exports_statement ON exports (statement_id);
