-- Preserve reconciled legacy input order for the unchanged ATM tie selection.
ALTER TABLE options_chain ADD COLUMN v1_row_order BIGINT;
