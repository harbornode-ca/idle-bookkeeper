-- The QuickBooks payment method submitted with vendor purchases paid
-- from each IBK account (chosen from the imported QB payment methods).
ALTER TABLE accounts ADD COLUMN qb_payment_method TEXT NOT NULL DEFAULT '';
