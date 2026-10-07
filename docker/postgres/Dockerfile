# Compléter l'image officielle avec TLS obligatoire et une authentification SCRAM.
FROM postgres:18

COPY docker/postgres/entrypoint.sh /usr/local/bin/crin-serein-postgres.sh
COPY docker/postgres/pg_hba.conf /etc/postgresql/pg_hba.conf
RUN chmod 0755 /usr/local/bin/crin-serein-postgres.sh

ENTRYPOINT ["/usr/local/bin/crin-serein-postgres.sh"]
CMD ["postgres", "-c", "ssl=on", "-c", "ssl_cert_file=/run/postgresql/tls/server.crt", "-c", "ssl_key_file=/run/postgresql/tls/server.key", "-c", "ssl_min_protocol_version=TLSv1.2", "-c", "hba_file=/etc/postgresql/pg_hba.conf", "-c", "password_encryption=scram-sha-256"]
