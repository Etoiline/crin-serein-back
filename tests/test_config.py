"""Vérifier le chargement de la configuration et le traitement du secret PostgreSQL.

Les cas d'URL vérifient à la fois la conservation des caractères réservés et le masquage
de l'affichage. Les sources de secret concurrentes, fichiers absents et modes TLS non
vérifiés doivent être refusés au chargement.
"""

from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import make_url

from crin_serein.core.config import Settings


def test_database_url_preserves_and_hides_password(settings: Settings) -> None:
    """Les caractères réservés doivent survivre à l'URL sans apparaître dans son affichage."""
    password = "test:p@ss/word%only"
    values = settings.model_dump()
    values["postgres_password"] = SecretStr(password)
    configuration = Settings(_env_file=None, **values)
    url = configuration.database_url

    assert url.drivername == "postgresql+psycopg"
    assert make_url(url.render_as_string(hide_password=False)).password == password
    assert password not in str(url)


@pytest.mark.parametrize("port", [0, 65536])
def test_invalid_database_port_is_rejected(settings: Settings, port: int) -> None:
    """Une erreur de port doit être détectée avant une tentative de connexion."""
    values = settings.model_dump()
    values["postgres_port"] = port

    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


def test_empty_database_password_is_rejected(settings: Settings) -> None:
    """Le démarrage exige une valeur explicite pour le secret PostgreSQL."""
    values = settings.model_dump()
    values["postgres_password"] = SecretStr("")

    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


def test_env_file_accepts_compose_parameters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Le même fichier peut contenir les ports Docker et les paramètres de l'application."""
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    environment_file = tmp_path / ".env"
    environment_file.write_text(
        "POSTGRES_PASSWORD=test-only-placeholder\n"
        "POSTGRES_HOST=db\n"
        "POSTGRES_PORT=5432\n"
        "API_PORT=8001\n"
        "DB_PORT=5434\n",
        encoding="utf-8",
    )

    certificate = tmp_path / "test-ca.crt"
    certificate.write_text("test-only-placeholder", encoding="utf-8")
    configuration = Settings(_env_file=environment_file, postgres_sslrootcert=certificate)

    assert configuration.postgres_host == "db"
    assert configuration.postgres_port == 5432
    assert configuration.postgres_password is not None
    assert configuration.postgres_password.get_secret_value() == "test-only-placeholder"


def test_secret_file_is_loaded_and_hidden(settings: Settings, tmp_path: Path) -> None:
    """Un secret monté doit fonctionner sans apparaître dans la représentation de Settings."""
    secret_file = tmp_path / "postgres_password"
    password = "private:file:p@ssword"
    secret_file.write_text(password + "\n", encoding="utf-8")
    values = settings.model_dump()
    values.update(postgres_password=None, postgres_password_file=secret_file)

    configuration = Settings(_env_file=None, **values)

    assert configuration.database_url.password == password
    assert password not in repr(configuration)


@pytest.mark.parametrize("mode", ["disable", "allow", "prefer", "require", "verify-ca"])
def test_unverified_tls_modes_are_rejected(settings: Settings, mode: str) -> None:
    """La configuration ne doit jamais accepter un repli vers une connexion non vérifiée."""
    values = settings.model_dump()
    values["postgres_sslmode"] = mode
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


def test_missing_trust_certificate_is_rejected(settings: Settings, tmp_path: Path) -> None:
    """Refuser le démarrage si l'autorité PostgreSQL configurée n'est pas accessible."""
    values = settings.model_dump()
    values["postgres_sslrootcert"] = tmp_path / "absent.crt"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


def test_two_secret_sources_are_rejected(settings: Settings, tmp_path: Path) -> None:
    """Une valeur ambiguë ne doit pas masquer un secret encore présent dans l'environnement."""
    values = settings.model_dump()
    values["postgres_password_file"] = tmp_path / "secret"
    with pytest.raises(ValidationError) as failure:
        Settings(_env_file=None, **values)
    assert "test-only-placeholder" not in str(failure.value)


def test_missing_secret_file_is_rejected(settings: Settings, tmp_path: Path) -> None:
    """Une erreur de fichier donne un message sans contenu de connexion."""
    values = settings.model_dump()
    values.update(postgres_password=None, postgres_password_file=tmp_path / "absent")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)
