CREATE TABLE return_keywords (
    id INTEGER PRIMARY KEY,
    client_id INTEGER REFERENCES clients (id),
    keyword TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX return_keywords_unique
    ON return_keywords (COALESCE (client_id, -1), keyword);

INSERT INTO return_keywords (keyword) VALUES
    ('REFUND'),
    ('RETURN'),
    ('REIMBURS'),
    ('REVERSAL');

CREATE TABLE suppressed_keywords (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    kind TEXT NOT NULL CHECK (kind IN ('payment', 'return')),
    keyword TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX suppressed_keywords_unique
    ON suppressed_keywords (client_id, kind, keyword);

CREATE TABLE taxes (
    id INTEGER PRIMARY KEY,
    client_id INTEGER NOT NULL REFERENCES clients (id),
    kind TEXT NOT NULL CHECK (kind IN ('hst_gst', 'pst')),
    name TEXT NOT NULL,
    rate_e4 INTEGER NOT NULL CHECK (rate_e4 > 0 AND rate_e4 < 1000000),
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX taxes_client_kind ON taxes (client_id, kind);

ALTER TABLE transactions ADD COLUMN hst_gst_tax_id INTEGER REFERENCES taxes (id);
ALTER TABLE transactions ADD COLUMN pst_tax_id INTEGER REFERENCES taxes (id);
