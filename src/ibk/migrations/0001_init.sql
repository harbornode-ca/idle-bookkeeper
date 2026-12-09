-- Baseline schema. Domain tables (clients, accounts, vendors, statements, ...) are added in later migrations.
CREATE TABLE IF NOT EXISTS app_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
