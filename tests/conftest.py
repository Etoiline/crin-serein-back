"""Construire les ressources éphémères communes aux tests HTTP et de configuration.

Chaque test reçoit ses propres réglages, sa base SQLite et son application. Aucune
fixture ne charge le .env de travail ni les secrets PostgreSQL réels. Ces tests
vérifient les contrats HTTP ; les contraintes et courses propres à PostgreSQL sont
exercées séparément dans les tests marqués postgres.

Les substitutions passent par la fabrique d'application et les dépendances partagées. Le
périmètre de chaque fixture conditionne l'isolation : une session, une boîte fictive ou
un moteur ne doit pas conserver de données d'un scénario précédent.
"""

from collections.abc import Iterator
from pathlib import Path
from sqlite3 import Connection
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine
from sqlalchemy.pool import StaticPool

from crin_serein.auth import models  # noqa: F401
from crin_serein.core.config import Settings
from crin_serein.core.search import normalize_search_text
from crin_serein.db.base import Base
from crin_serein.main import create_app
from tests.auth_support import Mailbox


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Valider des réglages fictifs avec un fichier temporaire sans certificat réel.

    _env_file=None exclut le .env local. Settings exige un chemin de CA existant ;
    le fichier factice suffit car le moteur injecté est SQLite et n'ouvre aucune
    connexion TLS. tmp_path est propre au test et nettoyé par pytest.
    """
    # Compose peut encore transmettre les origines d'une ancienne installation
    # même avec _env_file=None. Exercer les valeurs locales du code dans chaque
    # scénario, puis laisser pytest restaurer l'environnement du processus.
    # Les tests d'une liste restreinte la fournissent explicitement à Settings.
    monkeypatch.delenv("PUBLIC_WEB_URL", raising=False)
    monkeypatch.delenv("ALLOWED_WEB_ORIGINS", raising=False)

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
        # Les scénarios HTTP contrôlent leurs propres transactions SQLite ; les
        # tests de maintenance activent explicitement les tâches et leur horloge.
        rate_limit_cleanup_enabled=False,
        auth_cleanup_enabled=False,
    )


@pytest.fixture
def database_engine() -> Iterator[Engine]:
    """Partager une base SQLite en mémoire entre le test et les threads de TestClient.

    StaticPool réutilise la même connexion, nécessaire à une base sans fichier.
    check_same_thread=False autorise le thread HTTP à y accéder. create_all ne
    concerne que cette base neuve : les services PostgreSQL utilisent Alembic.
    Le finally libère la ressource même si une assertion échoue.
    """
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # Les tests HTTP exercent les vrais modèles sur une base entièrement éphémère.
    Base.metadata.create_all(engine)
    # SQLite reçoit le même pliage Unicode que les fonctions natives PostgreSQL.
    with engine.connect() as connection:
        cast(Connection, connection.connection.driver_connection).create_function(
            "crin_search_text", 1, normalize_search_text, deterministic=True
        )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def application(settings: Settings, database_engine: Engine) -> FastAPI:
    """Injecter les ressources du test sans utiliser le moteur global du service."""
    return create_app(settings=settings, engine=database_engine)


@pytest.fixture
def client(application: FastAPI) -> Iterator[TestClient]:
    """Ouvrir le client avec le cycle de vie et le fermer après le scénario.

    Le contexte déclenche lifespan comme au démarrage et à l'arrêt du serveur.
    Les cookies sont conservés par le client uniquement pendant ce test.
    """
    with TestClient(application) as test_client:
        yield test_client


@pytest.fixture
def mailbox() -> Mailbox:
    """Capturer les seuls emails du scénario, sans fournisseur ni destinataire réel."""
    return Mailbox()


@pytest.fixture
def auth_client(
    settings: Settings, database_engine: Engine, mailbox: Mailbox
) -> Iterator[TestClient]:
    """Partager les parcours authentifiés entre les tests publics et privés.

    Le client possède l'origine autorisée et conserve les cookies ; la boîte
    injectée remplace SMTP. Les deux groupes passent par les vrais contrôles HTTP.
    """
    with TestClient(
        create_app(settings, database_engine, mailbox), headers={"Origin": settings.public_web_url}
    ) as test_client:
        yield test_client
