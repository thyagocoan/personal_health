-- Synthetic fixture: breaks a unique index with a canary value.
INSERT INTO health.item (item_id, label) VALUES (1, 'synthetic');
INSERT INTO health.item_tag (item_id, tag) VALUES (1, 'CANARY-51d2e8-tag');
INSERT INTO health.item_tag (item_id, tag) VALUES (1, 'canary-51d2e8-TAG');
