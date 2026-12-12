-- The default QuickBooks date format is now the international
-- YYYY-MM-DD. Rows still on the old MM/DD/YYYY default move to it;
-- formats detected from imports or chosen by hand (DD/MM/YYYY,
-- or an explicit MM/DD/YYYY set after detection) are re-detectable
-- on the next import.
UPDATE qb_settings SET date_format = 'YYYY-MM-DD' WHERE date_format = 'MM/DD/YYYY';
