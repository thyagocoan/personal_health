-- Synthetic fixture: transaction control is not allowed in a migration file.
CREATE TABLE health.should_not_exist (id integer);
COMMIT;
