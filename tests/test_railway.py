"""Contrôler les domaines de la démo, les secrets par processus, le TLS et le relais d'IP.

Chaque essai de génération utilise un dossier temporaire et des domaines fictifs.
Le relais d'adresse IP n'est accepté qu'avec sa preuve dédiée. Les identifiants
de migration doivent disparaître de l'environnement du processus HTTP.
"""

import base64
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography import x509
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine

from crin_serein.core.config import Settings
from crin_serein.main import create_app
from scripts.prepare_railway import main, prepare
from scripts.railway import certificate_file, runtime_environment

DATABASE_HOST = "postgres.railway.internal"
SUPPORT_EMAIL = "contact@club.example.org"


def test_generated_secrets_are_distinct_and_certificate_matches_private_host(
    tmp_path: Path,
) -> None:
    """Produire une base dédiée et une CA neuve, sans écraser des secrets existants."""
    directory = tmp_path / "railway"
    public_url = "https://web-demo.up.railway.app"
    prepare(directory, DATABASE_HOST, SUPPORT_EMAIL, public_url)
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
    # Sans alias, le domaine fourni doit être le seul autorisé. Aucun domaine
    # hérité d'une autre installation ne doit recevoir cette autorisation.
    assert api["PUBLIC_WEB_URL"] == public_url
    assert json.loads(api["ALLOWED_WEB_ORIGINS"] or "") == [public_url]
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
        prepare(directory, DATABASE_HOST, SUPPORT_EMAIL, public_url)


def test_railway_cli_generates_origins_accepted_by_the_api(tmp_path: Path) -> None:
    """Relire les variables de la commande avec les contrôles de production de l'API."""
    directory = tmp_path / "demo"
    main(
        [
            "--directory",
            str(directory),
            "--database-host",
            DATABASE_HOST,
            "--support-email",
            SUPPORT_EMAIL,
            "--public-web-url",
            "HTTPS://Demo.Example.org:443/",
            "--allowed-web-origin",
            "https://www.example.org/",
            "--allowed-web-origin",
            "https://demo.example.org",
            "--allowed-web-origin",
            "https://WWW.example.org:443",
            "--allowed-web-origin",
            "https://demo.example.org:8443",
        ]
    )
    # Les références entre services sont résolues par Railway. Ici, on laisse
    # ces références intactes et on isole Settings du .env et du poste de travail.
    api = dotenv_values(directory / "api.env", interpolate=False)
    with patch.dict("os.environ", {k: v for k, v in api.items() if v is not None}, clear=True):
        configuration = Settings(_env_file=None, postgres_sslrootcert=directory / "postgres_ca.crt")
    assert configuration.environment == "production"
    assert configuration.auth_cookie_secure
    assert configuration.public_web_url == "https://demo.example.org"
    assert configuration.allowed_web_origins == [
        "https://demo.example.org",
        "https://www.example.org",
        "https://demo.example.org:8443",
    ]
    # Une seule compilation du front doit fonctionner sur ces trois origines.
    web = dotenv_values(directory / "web.env", interpolate=False)
    assert web["VITE_API_BASE_URL"] == "/api"
    assert web["API_UPSTREAM"] == "http://${{Api.RAILWAY_PRIVATE_DOMAIN}}:8000"
    assert web["API_PROXY_SECRET"] == "${{Api.TRUSTED_PROXY_SECRET}}"


@pytest.mark.parametrize(
    "origin",
    [
        "http://demo.example.org",
        "https://*.example.org",
        "https://demo.example.org/path",
        "https://demo.example.org?next=/",
        "https://demo.example.org#fragment",
        "https://user:private@demo.example.org",
        "https://demo.example.org:0",
        "https://demo.example.org:65536",
        "https://demo..example.org",
        "https://api.railway.internal",
        "https://demo.example.org\nAUTH_COOKIE_SECURE=false",
    ],
)
def test_invalid_railway_origin_never_creates_secrets(tmp_path: Path, origin: str) -> None:
    """Appliquer les mêmes refus à l'URL principale et aux alias avant toute écriture."""
    directory = tmp_path / "demo"
    with pytest.raises(ValueError, match="--public-web-url") as error:
        prepare(directory, DATABASE_HOST, SUPPORT_EMAIL, origin)
    assert origin not in str(error.value)
    with pytest.raises(ValueError, match="--allowed-web-origin"):
        prepare(
            directory,
            DATABASE_HOST,
            SUPPORT_EMAIL,
            "https://demo.example.org",
            allowed_web_origins=["https://www.example.org", origin],
        )
    assert not directory.exists()


@pytest.mark.parametrize(
    ("arguments", "option"),
    [
        (["--support-email", SUPPORT_EMAIL], "--public-web-url"),
        (
            ["--public-web-url", "https://demo.example.org", "--support-email", "test@example.net"],
            "--support-email",
        ),
    ],
)
def test_railway_cli_requires_explicit_deployment_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], arguments: list[str], option: str
) -> None:
    """Interrompre la commande sans domaine ou avec une adresse refusée en production."""
    directory = tmp_path / "demo"
    with pytest.raises(SystemExit) as error:
        main(["--directory", str(directory), "--database-host", DATABASE_HOST, *arguments])
    assert error.value.code == 2
    assert option in capsys.readouterr().err
    assert not directory.exists()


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
