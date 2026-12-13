#!/bin/sh
# Runs once, when the postgres volume is first initialised (docker-entrypoint-initdb.d).
# Creates the two login roles of LOCAL_STORAGE.md section 1.2 and hands database
# phi_local to phi_migrator. Schema `health`, table rights for phi_app and default
# privileges are created by migration 0001, not here.
# Passwords are read from files into psql variables, never from the command line.
set -eu
PHI_INIT_MIGRATOR_PASSWORD="$(cat "$PHI_DB_MIGRATOR_PASSWORD_FILE")"
PHI_INIT_APP_PASSWORD="$(cat "$PHI_DB_APP_PASSWORD_FILE")"
export PHI_INIT_MIGRATOR_PASSWORD PHI_INIT_APP_PASSWORD
psql --set=ON_ERROR_STOP=1 --no-psqlrc --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv migrator_password PHI_INIT_MIGRATOR_PASSWORD
\getenv app_password PHI_INIT_APP_PASSWORD
CREATE ROLE phi_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    PASSWORD :'migrator_password';
CREATE ROLE phi_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
    PASSWORD :'app_password';
ALTER DATABASE phi_local OWNER TO phi_migrator;
REVOKE CONNECT, TEMPORARY ON DATABASE phi_local FROM PUBLIC;
GRANT CONNECT ON DATABASE phi_local TO phi_migrator, phi_app;
GRANT TEMPORARY ON DATABASE phi_local TO phi_app;
REVOKE CONNECT ON DATABASE postgres FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SQL
unset PHI_INIT_MIGRATOR_PASSWORD PHI_INIT_APP_PASSWORD
