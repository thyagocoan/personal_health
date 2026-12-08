#!/bin/sh
set -eu
umask 077
install -d -o postgres -g postgres -m 0700 /run/db-credentials
install -o postgres -g postgres -m 0400 /run/secrets/database_admin_password /run/db-credentials/admin
install -o postgres -g postgres -m 0400 /run/secrets/database_password /run/db-credentials/app
export POSTGRES_PASSWORD_FILE=/run/db-credentials/admin
export PHI_DB_APP_PASSWORD_FILE=/run/db-credentials/app
exec /usr/local/bin/docker-entrypoint.sh postgres
