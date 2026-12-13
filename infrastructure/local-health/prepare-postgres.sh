#!/bin/sh
# Entry point wrapper for the local companion's PostgreSQL (ADR-015).
# Copies the Compose secrets into a private tmpfs owned by the postgres user, so the
# image's entrypoint and init scripts can read them whatever permissions the host
# bind mount reports, then hands over to the official entrypoint with the command
# line from compose.local-health.yaml. No secret is placed in the environment of the
# server process or on any command line.
set -eu
umask 077
install -d -o postgres -g postgres -m 0700 /run/db-credentials
install -o postgres -g postgres -m 0400 /run/secrets/postgres_admin_password /run/db-credentials/admin
install -o postgres -g postgres -m 0400 /run/secrets/migrator_password /run/db-credentials/migrator
install -o postgres -g postgres -m 0400 /run/secrets/app_password /run/db-credentials/app
export POSTGRES_PASSWORD_FILE=/run/db-credentials/admin
export PHI_DB_MIGRATOR_PASSWORD_FILE=/run/db-credentials/migrator
export PHI_DB_APP_PASSWORD_FILE=/run/db-credentials/app
exec /usr/local/bin/docker-entrypoint.sh "$@"
