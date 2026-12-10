ALTER TABLE accounts ADD COLUMN date_input_format TEXT NOT NULL DEFAULT 'auto'
    CHECK (date_input_format IN ('auto', 'DD/MM', 'MM/DD'));
