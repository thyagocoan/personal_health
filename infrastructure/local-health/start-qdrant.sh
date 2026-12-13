#!/bin/sh
# Entry point wrapper for the local companion's public-literature Qdrant (ADR-015).
# Reads the two API keys from Compose secrets into Qdrant's configuration variables
# for this process only, so they appear neither in the Compose file nor in
# `docker inspect`, then starts the image's own entrypoint.
set -eu
QDRANT__SERVICE__API_KEY="$(cat /run/secrets/qdrant_api_key)"
QDRANT__SERVICE__READ_ONLY_API_KEY="$(cat /run/secrets/qdrant_read_key)"
if [ -z "$QDRANT__SERVICE__API_KEY" ] || [ -z "$QDRANT__SERVICE__READ_ONLY_API_KEY" ]; then
    echo "Qdrant API key files are empty; run scripts/local_storage.py init." >&2
    exit 1
fi
export QDRANT__SERVICE__API_KEY QDRANT__SERVICE__READ_ONLY_API_KEY
cd /qdrant
exec ./entrypoint.sh "$@"
