#!/bin/sh
# El disco persistente se monta como root: se entrega a la cuenta sin privilegios y se arranca con ella.
set -e
mkdir -p "$RUMBO_DATA"
chown -R suragil:suragil "$RUMBO_DATA"
exec setpriv --reuid=suragil --regid=suragil --init-groups python /app/server.py "$@"
