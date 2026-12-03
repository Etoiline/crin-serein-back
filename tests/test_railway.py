"""Contrôler les secrets par processus, les certificats générés et le relais d'IP authentifié.

Les variables générées sont analysées sans afficher leurs secrets. Le relais d'adresse
IP n'est accepté qu'avec sa preuve dédiée ; les identifiants de migration doivent
disparaître de l'environnement du processus HTTP.
"""

import base64
from pathlib import Path

import pytest
from cryptography import x509
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine

from crin_serein.core.config import Settings
from crin_serein.main import create_app
from scripts.prepare_railway import prepare
from scripts.railway import certificate_file, runtime_environment


def test_generated_secrets_are_distinct_and_certificate_matches_private_host(
    tmp_path: Path,
) -> None:
    """Produire une base dédiée et une CA neuve, sans écraser des secrets existants."""
    directory = tmp_path / "railway"
    prepare(directory, "postgres.railway.internal", "contact@etoiline.dev")
    values = dotenv_values(directory / "postgres.env", interpolate=False)
    assert (
        len(
            {
                values["POSTGRES_PASSWORD"],
                values["POSTGRES_MIGRATION_PASSWORD"],
                values["POSTGRES_APP_PASSWORD"],
            }
        )
        == 3
    )
    server = x509.load_pem_x509_certificate((directory / "postgres_server.crt").read_bytes())
    ca = x509.load_pem_x509_certificate((directory / "postgres_ca.crt").read_bytes())
    server.verify_directly_issued_by(ca)
    names = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.DNSName) == ["postgres.railway.internal"]
    api = dotenv_values(directory / "api.env", interpolate=False)
    assert api["POSTGRES_PASSWORD"] == "${{Postgres.POSTGRES_APP_PASSWORD}}"
    assert api["POSTGRES_DB"] == "${{Postgres.POSTGRES_DB}}"
    assert api["ACCOUNT_JOBS_ENABLED"] == "false"
    # Les fichiers de déploiement proposent les mêmes plafonds que l'API par défaut.
    for name in (
        "demo_max_horses",
        "demo_max_care_events",
        "demo_max_reminders",
        "demo_max_photo_bytes",
        "demo_write_limit",
        "demo_write_window_seconds",
    ):
        assert api[name.upper()] == str(Settings.model_fields[name].default)
    decoded = {
        "POSTGRES_CA_CERT_B64": base64.b64encode(
            (directory / "postgres_ca.crt").read_bytes()
        ).decode("ascii")
    }
    assert (
        certificate_file(decoded, tmp_path).read_bytes()
        == (directory / "postgres_ca.crt").read_bytes()
    )
    with pytest.raises(FileExistsError):
        prepare(directory, "postgres.railway.internal", "contact@etoiline.dev")


def test_http_environment_drops_migration_credentials() -> None:
    """L'environnement HTTP conserve le rôle limité ; celui d'Alembic reçoit le rôle DDL."""
    source = {
        "POSTGRES_USER": "app",
        "POSTGRES_PASSWORD": "app-only",
        "POSTGRES_MIGRATION_USER": "migration",
        "POSTGRES_MIGRATION_PASSWORD": "ddl-only",
    }
    http = runtime_environment(source)
    migration = runtime_environment(source, migrate=True)
    assert http["POSTGRES_USER"] == "app"
    assert http["POSTGRES_PASSWORD"] == "app-only"
    assert migration["POSTGRES_USER"] == "migration"
    assert migration["POSTGRES_PASSWORD"] == "ddl-only"
    assert "ddl-only" not in http.values()
    assert not any(key.startswith("POSTGRES_MIGRATION_") for key in migration)
    assert "POSTGRES_MIGRATION_PASSWORD" in source


def test_only_authenticated_proxy_can_supply_client_ip(
    settings: Settings,
    database_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuser les appels directs et les faux X-Forwarded-For, puis employer l'IP du relais."""
    from crin_serein.auth import session_services

    seen: list[str] = []
    monkeypatch.setattr(
        session_services, "limit_ip", lambda request, *_: seen.append(request.client.host)
    )
    configuration = settings.model_copy(update={"trusted_proxy_secret": SecretStr("s" * 40)})
    with TestClient(create_app(configuration, database_engine)) as client:
        assert client.get("/health/ready").status_code == 200
        assert (
            client.get("/auth/csrf", headers={"X-Forwarded-For": "203.0.113.7"}).status_code == 403
        )
        assert (
            client.get(
                "/auth/csrf",
                headers={
                    "X-Crin-Proxy": "s" * 40,
                    "X-Crin-Client-IP": "invalide",
                },
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/auth/csrf",
                headers={
                    "X-Crin-Proxy": "s" * 40,
                    "X-Crin-Client-IP": "203.0.113.8",
                    "X-Forwarded-For": "203.0.113.7",
                },
            ).status_code
            == 200
        )
        assert seen == ["203.0.113.8"]
