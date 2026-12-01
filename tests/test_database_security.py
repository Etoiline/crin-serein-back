"""Tester les droits réels et TLS sur PostgreSQL, avec des tables d'essai supprimées ensuite.

Les opérations CRUD autorisées sont séparées des tentatives DDL ou d'accès au suivi
Alembic. Les refus TLS portent sur le chiffrement, le nom du serveur et la confiance du
certificat : un mot de passe correct ne suffit pas à valider une connexion.
"""

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from psycopg import sql
from psycopg.errors import InsufficientPrivilege

from crin_serein.core.config import Settings

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1",
        reason="Lancer le service database-tests pour vérifier PostgreSQL réel",
    ),
]


def connect(settings: Settings, **overrides: Any) -> psycopg.Connection[tuple[Any, ...]]:
    """Construire une connexion test sans jamais afficher son mot de passe."""
    assert settings.postgres_password is not None
    arguments: dict[str, Any] = {
        "host": settings.postgres_host,
        "port": settings.postgres_port,
        "dbname": settings.postgres_db,
        "user": settings.postgres_user,
        "password": settings.postgres_password.get_secret_value(),
        **settings.database_connect_args,
    }
    arguments.update(overrides)
    return psycopg.connect(**arguments)


@pytest.fixture
def app_settings() -> Settings:
    """Lire uniquement le compte API dans le conteneur de vérification dédié."""
    return Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )


@pytest.fixture
def app_connection(app_settings: Settings) -> Iterator[psycopg.Connection[tuple[Any, ...]]]:
    """Annuler les transactions, même si une opération supposée interdite réussissait."""
    connection = connect(app_settings)
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()


@pytest.fixture
def probe_table(app_connection: psycopg.Connection[tuple[Any, ...]]) -> Iterator[str]:
    """Créer un objet isolé avec le rôle de migration pour tester les droits automatiques."""
    name = f"security_probe_{uuid.uuid4().hex}"
    configuration = Settings(_env_file=None)
    with connect(configuration) as migration:
        migration.execute(
            sql.SQL("CREATE TABLE {} (id SERIAL PRIMARY KEY, note TEXT NOT NULL)").format(
                sql.Identifier("public", name)
            )
        )
        migration.commit()
        try:
            yield name
        finally:
            # Libérer les verrous même si une opération interdite réussissait par erreur.
            app_connection.rollback()
            migration.rollback()
            migration.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier("public", name)))


def test_api_can_perform_crud(
    app_connection: psycopg.Connection[tuple[Any, ...]], probe_table: str
) -> None:
    """Les futures tables et leurs séquences autorisent les opérations métier habituelles."""
    table = sql.Identifier("public", probe_table)
    row = app_connection.execute(
        sql.SQL("INSERT INTO {} (note) VALUES (%s) RETURNING id").format(table), ("test",)
    ).fetchone()
    assert row is not None
    app_connection.execute(
        sql.SQL("UPDATE {} SET note = %s WHERE id = %s").format(table), ("updated", row[0])
    )
    assert app_connection.execute(
        sql.SQL("SELECT note FROM {} WHERE id = %s").format(table), (row[0],)
    ).fetchone() == ("updated",)
    app_connection.execute(sql.SQL("DELETE FROM {} WHERE id = %s").format(table), (row[0],))
    assert app_connection.execute(sql.SQL("SELECT count(*) FROM {}").format(table)).fetchone() == (
        0,
    )
    app_connection.rollback()


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE public.forbidden_security_probe (id INTEGER)",
        "ALTER TABLE {} ADD COLUMN forbidden INTEGER",
        "DROP TABLE {}",
        "TRUNCATE TABLE {}",
    ],
)
def test_api_cannot_change_structure(
    app_connection: psycopg.Connection[tuple[Any, ...]], probe_table: str, statement: str
) -> None:
    """L'API ne peut créer, altérer, supprimer ou vider une table par une commande DDL."""
    query = sql.SQL(statement).format(sql.Identifier("public", probe_table))
    with pytest.raises(InsufficientPrivilege):
        app_connection.execute(query)
    app_connection.rollback()


def test_api_cannot_access_migration_tracking(
    app_connection: psycopg.Connection[tuple[Any, ...]],
) -> None:
    """Empêcher l'API de lire ou de réécrire la révision utilisée par Alembic."""
    with pytest.raises(InsufficientPrivilege):
        app_connection.execute("SELECT * FROM migrations.alembic_version")


def test_api_cannot_assume_migration_role(
    app_connection: psycopg.Connection[tuple[Any, ...]],
) -> None:
    """L'absence d'appartenance à un rôle empêche de récupérer les droits de migration."""
    with pytest.raises(InsufficientPrivilege):
        app_connection.execute(
            sql.SQL("SET ROLE {}").format(sql.Identifier(os.environ["POSTGRES_USER"]))
        )


def test_application_and_migration_roles_have_no_admin_privileges(
    app_connection: psycopg.Connection[tuple[Any, ...]],
) -> None:
    """Aucun compte applicatif ne peut gérer les rôles, les bases ou contourner les droits."""
    rows = app_connection.execute(
        "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
        "FROM pg_roles WHERE rolname IN (%s, %s)",
        (os.environ["POSTGRES_USER"], os.environ["POSTGRES_APP_USER"]),
    ).fetchall()
    assert len(rows) == 2
    assert all(not any(row) for row in rows)
    assert app_connection.execute(
        "SELECT has_database_privilege(current_user, current_database(), 'CREATE'), "
        "has_database_privilege(current_user, current_database(), 'TEMP')"
    ).fetchone() == (False, False)


def test_connection_is_encrypted(app_connection: psycopg.Connection[tuple[Any, ...]]) -> None:
    """Vérifier dans PostgreSQL que le canal effectif utilise TLS."""
    row = app_connection.execute(
        "SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
    ).fetchone()
    assert row is not None and row[0] is True
    assert row[1] in {"TLSv1.2", "TLSv1.3"}


def test_server_rejects_plaintext(app_settings: Settings) -> None:
    """Même avec le bon secret, PostgreSQL refuse un client qui désactive TLS."""
    with pytest.raises(psycopg.OperationalError, match="no encryption"):
        connect(app_settings, sslmode="disable")


def test_client_rejects_wrong_password(app_settings: Settings) -> None:
    """Le chiffrement ne dispense pas de l'authentification du compte PostgreSQL."""
    with pytest.raises(psycopg.OperationalError, match="password authentication failed"):
        connect(app_settings, password="deliberately-wrong-test-password")


def test_client_rejects_wrong_server_name(
    app_settings: Settings,
    app_connection: psycopg.Connection[tuple[Any, ...]],
) -> None:
    """Se connecter à la bonne IP avec un faux nom doit échouer sur le certificat."""
    address = app_connection.execute("SELECT host(inet_server_addr())").fetchone()
    assert address is not None
    with pytest.raises(psycopg.OperationalError, match="does not match host name"):
        connect(app_settings, host="incorrect.example", hostaddr=address[0])


def test_client_rejects_untrusted_certificate(app_settings: Settings, tmp_path: Path) -> None:
    """Un certificat signé par une autre autorité ne doit pas être accepté."""
    # Un nom distinct évite qu'OpenSSL essaie une clé étrangère comme celle de
    # l'émetteur réel, avec des erreurs RSA variables selon les clés aléatoires.
    # L'autorité de test est valide ; seul le lien de confiance doit être refusé.
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Crin Serein untrusted test CA")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    untrusted_ca = tmp_path / "untrusted_ca.crt"
    untrusted_ca.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    with pytest.raises(psycopg.OperationalError, match="SSL error: certificate verify failed"):
        connect(app_settings, sslrootcert=str(untrusted_ca))
