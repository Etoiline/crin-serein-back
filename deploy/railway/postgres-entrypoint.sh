#!/bin/sh
# Matérialiser les certificats propres à Railway sans embarquer de clé dans l'image.
#
# Le base64 transporte des octets dans les variables du service, sans les chiffrer. Les
# fichiers décodés appartiennent à postgres et la clé est limitée à son propriétaire
# avant le transfert au démarrage officiel.
set -eu
install -d -m 0700 -o postgres -g postgres /run/postgresql/tls
printf '%s' "$POSTGRES_SERVER_CERT_B64" | base64 -d > /run/postgresql/tls/server.crt
printf '%s' "$POSTGRES_SERVER_KEY_B64" | base64 -d > /run/postgresql/tls/server.key
chown postgres:postgres /run/postgresql/tls/server.crt /run/postgresql/tls/server.key
chmod 0644 /run/postgresql/tls/server.crt
chmod 0600 /run/postgresql/tls/server.key
exec /usr/local/bin/docker-entrypoint.sh "$@"
