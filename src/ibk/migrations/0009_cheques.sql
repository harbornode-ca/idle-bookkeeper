ALTER TABLE transactions ADD COLUMN payee TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN memo TEXT NOT NULL DEFAULT '';
ALTER TABLE transactions ADD COLUMN low_confidence INTEGER NOT NULL DEFAULT 0 CHECK (low_confidence IN (0, 1));
ALTER TABLE transactions ADD COLUMN confidence_notes TEXT NOT NULL DEFAULT '';
