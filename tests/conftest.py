"""Isoler les tests HTTP de la base PostgreSQL utilisée en développement."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine
from sqlalchemy.pool import StaticPool

from crin_serein.core.config import Settings
from crin_serein.main import create_app


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Fournir des valeurs fictives sans charger le fichier .env réel."""
    # Aucun moteur PostgreSQL n'utilise ce fichier dans les tests HTTP avec SQLite.
    certificate = tmp_path / "test-ca.crt"
    certificate.write_text("test-only-placeholder", encoding="utf-8")
    return Settings(
        _env_file=None,
        app_name="Crin Serein Test API",
        postgres_host="127.0.0.1",
        postgres_port=5434,
        postgres_db="crin_serein_test",
        postgres_user="crin_serein_test",
        postgres_password=SecretStr("test-only-placeholder"),
        postgres_password_file=None,
        postgres_sslrootcert=certificate,
    )


@pytest.fixture
def database_engine() -> Iterator[Engine]:
    """Utiliser une connexion SQLite partagée entre le test et le thread HTTP."""
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def application(settings: Settings, database_engine: Engine) -> FastAPI:
    """Construire une application indépendante pour chaque test."""
    return create_app(settings=settings, engine=database_engine)


@pytest.fixture
def client(application: FastAPI) -> Iterator[TestClient]:
    """Exécuter également le cycle de vie de l'application."""
    with TestClient(application) as test_client:
        yield test_client
