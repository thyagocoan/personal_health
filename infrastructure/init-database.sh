#!/bin/sh
set -eu
export PHI_INIT_APP_PASSWORD="$(cat "$PHI_DB_APP_PASSWORD_FILE")"
psql --set=ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\getenv app_password PHI_INIT_APP_PASSWORD
CREATE ROLE insole LOGIN PASSWORD :'app_password';
ALTER DATABASE personal_health OWNER TO insole;
REVOKE CONNECT ON DATABASE personal_health FROM PUBLIC;
SQL
unset PHI_INIT_APP_PASSWORD
