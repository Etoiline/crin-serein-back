#!/bin/sh
# Préparer les rôles limités uniquement sur un volume neuf, avant les migrations.
#
# Le script échoue si une variable obligatoire manque et groupe les permissions dans une
# transaction. Les privilèges par défaut concernent les futures tables créées par le
# rôle de migration, afin que le rôle API puisse utiliser les ajouts sans obtenir les
# droits de structure.
set -eu
: "${POSTGRES_MIGRATION_USER:?}"
: "${POSTGRES_MIGRATION_PASSWORD:?}"
: "${POSTGRES_APP_USER:?}"
: "${POSTGRES_APP_PASSWORD:?}"

# Les variables psql sont citées par PostgreSQL, jamais concaténées dans du SQL.
psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --set ON_ERROR_STOP=1 \
  --set "db=$POSTGRES_DB" --set "migration_user=$POSTGRES_MIGRATION_USER" \
  --set "migration_password=$POSTGRES_MIGRATION_PASSWORD" \
  --set "app_user=$POSTGRES_APP_USER" --set "app_password=$POSTGRES_APP_PASSWORD" <<'SQL'
BEGIN;
SELECT format('CREATE ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD %L', :'migration_user', :'migration_password') \gexec
SELECT format('CREATE ROLE %I WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD %L', :'app_user', :'app_password') \gexec
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO :"migration_user", :"app_user";
REVOKE ALL ON SCHEMA public FROM PUBLIC;
ALTER SCHEMA public OWNER TO :"migration_user";
GRANT USAGE ON SCHEMA public TO :"app_user";
CREATE SCHEMA migrations AUTHORIZATION :"migration_user";
REVOKE ALL ON SCHEMA migrations FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE :"migration_user" REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE :"migration_user" IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app_user";
ALTER DEFAULT PRIVILEGES FOR ROLE :"migration_user" IN SCHEMA public
  GRANT USAGE ON SEQUENCES TO :"app_user";
COMMIT;
SQL
