-- PST and the Deposit transaction type are removed from the app (possible
-- future features). Existing PST assignments are cleared, deposit-typed
-- transactions become receivables for review (they can be excluded at
-- reconciliation), and QuickBooks links for removed kinds are deleted.
-- The gst_hst_payable special link is kept; it is now shown as the
-- HST/GST account that expense ITCs are posted to.
UPDATE transactions SET pst_tax_id = NULL WHERE pst_tax_id IS NOT NULL;

UPDATE transactions
SET txn_type = 'receivable',
    txn_type_source = 'default',
    deposit_type_id = NULL,
    deposit_type_source = '',
    deposit_type_score = NULL
WHERE txn_type = 'deposit';

DELETE FROM qb_links WHERE entity_kind IN ('deposit_type', 'tax_item', 'tax_code', 'tax');
DELETE FROM qb_links WHERE entity_kind = 'special' AND role IN ('pst_payable', 'tax_vendor');
