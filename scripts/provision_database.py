"""Séparer les rôles PostgreSQL et protéger le suivi Alembic sans supprimer les données.

Le rôle administrateur prépare les permissions, le rôle de migration possède le schéma
et le rôle API utilise ses seules tables autorisées. Les privilèges par défaut assurent
que les tables créées par les migrations suivantes héritent de cette séparation.
"""

import os
import sys
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql

from crin_serein.core.config import Settings


def configure_role(
    connection: psycopg.Connection[tuple[Any, ...]], user: str, password_file: Path
) -> None:
    """Créer un compte sans pouvoir administratif et sans appartenance à un autre rôle."""
    membership = connection.execute(
        "SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = %s",
        (user,),
    ).fetchone()
    if membership is not None:
        raise ValueError("Un compte applicatif existant appartient à un autre rôle")
    if connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone() is None:
        connection.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(user)))
    password = password_file.read_text(encoding="utf-8").rstrip("\r\n")
    if not password:
        raise ValueError("Un secret PostgreSQL est vide")
    # Libpq produit le vérificateur SCRAM : aucun mot de passe en clair dans une requête SQL.
    verifier = connection.pgconn.encrypt_password(
        password.encode(), user.encode(), b"scram-sha-256"
    )
    connection.execute(
        sql.SQL(
            "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
            "NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD {}"
        ).format(sql.Identifier(user), sql.Literal(verifier.decode()))
    )
    connection.execute(
        sql.SQL("ALTER ROLE {} SET search_path TO public").format(sql.Identifier(user))
    )


def provision(
    connection: psycopg.Connection[tuple[Any, ...]],
    database: str,
    migration_user: str,
    app_user: str,
    secret_directory: Path,
) -> None:
    """Appliquer les droits existants et futurs dans une seule transaction réexécutable."""
    admin_user = connection.info.user
    if len({admin_user, migration_user, app_user}) != 3:
        raise ValueError("Les comptes administrateur, migration et API doivent être distincts")
    owner = connection.execute(
        "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s", (database,)
    ).fetchone()
    if owner is None or owner[0] in {app_user, migration_user}:
        raise ValueError("La base doit appartenir au compte d'administration")
    configure_role(connection, migration_user, secret_directory / "postgres_migration_password")
    configure_role(connection, app_user, secret_directory / "postgres_app_password")
    migration = sql.Identifier(migration_user)
    app = sql.Identifier(app_user)
    database_name = sql.Identifier(database)

    # PUBLIC concerne tous les comptes ; retirer aussi la création de tables temporaires.
    connection.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(database_name))
    for role in (migration, app):
        connection.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(database_name, role))
        connection.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database_name, role)
        )
    connection.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    connection.execute(sql.SQL("ALTER SCHEMA public OWNER TO {}").format(migration))
    connection.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(app))
    connection.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(app))
    connection.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(migration))
    connection.execute(
        sql.SQL("CREATE SCHEMA IF NOT EXISTS migrations AUTHORIZATION {}").format(migration)
    )
    connection.execute(sql.SQL("ALTER SCHEMA migrations OWNER TO {}").format(migration))
    connection.execute("REVOKE ALL ON SCHEMA migrations FROM PUBLIC")
    connection.execute(sql.SQL("REVOKE ALL ON SCHEMA migrations FROM {}").format(app))

    # Déplacer le suivi déjà créé par le socle initial plutôt que perdre sa révision.
    tracking = connection.execute(
        "SELECT to_regclass('public.alembic_version'), to_regclass('migrations.alembic_version')"
    ).fetchone()
    assert tracking is not None
    if tracking[0] is not None:
        if tracking[1] is not None:
            raise ValueError("Deux suivis Alembic existent ; aucune table n'a été supprimée")
        connection.execute("ALTER TABLE public.alembic_version SET SCHEMA migrations")
    if tracking[0] is not None or tracking[1] is not None:
        connection.execute(
            sql.SQL("ALTER TABLE migrations.alembic_version OWNER TO {}").format(migration)
        )
        connection.execute("REVOKE ALL ON TABLE migrations.alembic_version FROM PUBLIC")
        connection.execute(
            sql.SQL("REVOKE ALL ON TABLE migrations.alembic_version FROM {}").format(app)
        )

    # Transférer les éventuels objets du socle dans public, jamais les objets des extensions.
    objects = connection.execute(
        "SELECT c.relname, c.relkind FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'S', 'v', 'm', 'f') "
        "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid "
        "AND d.classid = 'pg_class'::regclass AND d.deptype = 'e') "
        "ORDER BY c.relkind = 'S'"
    ).fetchall()
    kinds = {
        "r": "TABLE",
        "p": "TABLE",
        "S": "SEQUENCE",
        "v": "VIEW",
        "m": "MATERIALIZED VIEW",
        "f": "FOREIGN TABLE",
    }
    for name, kind in objects:
        connection.execute(
            sql.SQL("ALTER {} {} OWNER TO {}").format(
                sql.SQL(kinds[kind]), sql.Identifier("public", name), migration
            )
        )

    connection.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC")
    connection.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {}").format(app))
    connection.execute(
        sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}").format(
            app
        )
    )
    connection.execute("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC")
    connection.execute(sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}").format(app))
    connection.execute(sql.SQL("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {}").format(app))
    # Les fonctions futures exigent un GRANT explicite pour éviter un EXECUTE public implicite.
    connection.execute("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC")
    connection.execute(
        sql.SQL("REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM {}").format(app)
    )
    connection.execute(
        sql.SQL(
            "ALTER DEFAULT PRIVILEGES FOR ROLE {} REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
        ).format(migration)
    )
    connection.execute(
        sql.SQL(
            "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}"
        ).format(migration, app)
    )
    connection.execute(
        sql.SQL(
            "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT USAGE ON SEQUENCES TO {}"
        ).format(migration, app)
    )


def main() -> None:
    """Exécuter la préparation avec le seul service autorisé à lire le secret administrateur."""
    secret_directory = Path("/run/secrets")
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_ADMIN_USER"],
        postgres_password_file=secret_directory / "postgres_admin_password",
        postgres_sslrootcert=secret_directory / "postgres_ca",
    )
    assert settings.postgres_password is not None
    try:
        with psycopg.connect(
            host=settings.postgres_host,
            port=settings.postgres_port,
            dbname=settings.postgres_db,
            user=settings.postgres_user,
            password=settings.postgres_password.get_secret_value(),
            connect_timeout=3,
            sslmode=settings.postgres_sslmode,
            sslrootcert=str(settings.postgres_sslrootcert),
        ) as connection:
            provision(
                connection,
                settings.postgres_db,
                os.environ["POSTGRES_MIGRATION_USER"],
                os.environ["POSTGRES_USER"],
                secret_directory,
            )
    except (psycopg.Error, OSError, ValueError) as error:
        # Ne jamais imprimer la requête, le DSN ou les paramètres contenant les secrets.
        print(f"Préparation PostgreSQL échouée ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1) from None
    print("Rôles PostgreSQL et droits préparés ; données existantes conservées.")


if __name__ == "__main__":
    main()
