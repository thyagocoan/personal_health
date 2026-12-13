-- phi:no-transaction
-- Synthetic fixture: runs outside a transaction and is idempotent.
CREATE INDEX CONCURRENTLY IF NOT EXISTS item_label_idx ON health.item (label);
CREATE INDEX CONCURRENTLY IF NOT EXISTS item_note_idx ON health.item (note);
