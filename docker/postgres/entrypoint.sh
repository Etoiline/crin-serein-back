#!/bin/sh
# Donner à PostgreSQL une copie de sa clé avec les permissions exigées, y compris sous Docker Windows.
set -eu

install -d -m 0700 -o postgres -g postgres /run/postgresql/tls
install -m 0644 -o postgres -g postgres /run/secrets/postgres_server_cert /run/postgresql/tls/server.crt
install -m 0600 -o postgres -g postgres /run/secrets/postgres_server_key /run/postgresql/tls/server.key

# L'entrypoint officiel prépare les données et abandonne ensuite les droits root.
exec /usr/local/bin/docker-entrypoint.sh "$@"
