#!/bin/sh
set -eu
# The ingress bridge permits Docker Desktop's loopback port forward. Remove
# default routes and allow only reply traffic on that interface.
ingress="$(ip -4 route show default | awk '{for (i=1;i<NF;i++) if ($i=="dev") print $(i+1)}')"
case "$ingress" in
    ""|*[!a-zA-Z0-9_.-]*) exit 1 ;;
esac
nft -f - <<RULES
table inet insole_ingress {
    chain output {
        type filter hook output priority 0; policy accept;
        oifname "$ingress" ct state established,related accept
        oifname "$ingress" drop
    }
}
RULES
if [ -n "$(ip -4 route show default)" ]; then ip -4 route del default; fi
if [ -n "$(ip -6 route show default)" ]; then ip -6 route del default; fi
if [ -n "$(ip -4 route show default)" ] || [ -n "$(ip -6 route show default)" ]; then
    exit 1
fi
exec node /app/start-local.mjs
