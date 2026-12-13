-- Synthetic fixture: creates a table, then breaks a CHECK constraint with a canary value.
CREATE TABLE health.created_then_rolled_back (id integer PRIMARY KEY);
INSERT INTO health.item (item_id, label, note) VALUES (1, 'synthetic', 'synthetic');
INSERT INTO health.item (item_id, label, note) VALUES (2, '', 'CANARY-7f3a9c-note');
