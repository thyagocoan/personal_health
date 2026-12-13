-- Synthetic fixture: holds its transaction for a moment so two runners overlap.
SELECT pg_sleep(1.5);
CREATE TABLE health.slow_marker (id integer PRIMARY KEY);
