# Conserver TLS vérifié et SCRAM sur la base privée de démonstration Railway.
#
# La création des rôles passe par /docker-entrypoint-initdb.d et concerne donc un volume
# neuf. Le redémarrage d'un volume existant conserve ses rôles et données ; le wrapper
# rematérialise uniquement les certificats nécessaires au processus.
FROM postgres:18
COPY docker/postgres/pg_hba.conf /etc/postgresql/pg_hba.conf
COPY deploy/railway/postgres-entrypoint.sh /usr/local/bin/crin-railway-postgres
COPY deploy/railway/init-roles.sh /docker-entrypoint-initdb.d/10-crin-roles.sh
RUN chmod 0755 /usr/local/bin/crin-railway-postgres /docker-entrypoint-initdb.d/10-crin-roles.sh
ENTRYPOINT ["/usr/local/bin/crin-railway-postgres"]
CMD ["postgres", "-c", "listen_addresses=*", "-c", "ssl=on", "-c", "ssl_cert_file=/run/postgresql/tls/server.crt", "-c", "ssl_key_file=/run/postgresql/tls/server.key", "-c", "ssl_min_protocol_version=TLSv1.2", "-c", "hba_file=/etc/postgresql/pg_hba.conf", "-c", "password_encryption=scram-sha-256"]
