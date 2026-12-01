"""Vérifier les contrats de santé et la réponse de l'API quand la base échoue.

Les tests distinguent la simple réponse du processus du contrôle réel de connexion SQL.
Une indisponibilité doit produire le statut prévu sans recopier l'exception technique,
et la documentation API reste accessible.
"""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError


def test_health_does_not_require_database(client: TestClient, database_engine: Engine) -> None:
    """Le processus doit rester observable même si aucune connexion SQL ne fonctionne."""
    with patch.object(
        database_engine, "connect", side_effect=RuntimeError("database down")
    ) as connect:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    connect.assert_not_called()


def test_readiness_checks_database(client: TestClient) -> None:
    """Le contrôle de disponibilité réalise une requête sur le moteur injecté."""
    response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "ok"}


def test_readiness_failure_does_not_disclose_details(
    client: TestClient,
    database_engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Une panne donne un 503 sans révéler les détails de connexion dans HTTP ou les logs."""
    private_detail = "private connection detail"
    failure = OperationalError(None, None, RuntimeError(private_detail))
    with patch.object(database_engine, "connect", side_effect=failure):
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}
    assert private_detail not in response.text
    assert private_detail not in caplog.text


@pytest.mark.parametrize("path", ["/docs", "/openapi.json"])
def test_api_documentation_is_available(client: TestClient, path: str) -> None:
    """Le socle doit exposer sa documentation sans dépendre de PostgreSQL."""
    response = client.get(path)

    assert response.status_code == 200
    if path == "/openapi.json":
        schema = response.json()
        assert schema["info"]["title"] == "Crin Serein Test API"
        assert {"/health", "/health/ready"} <= schema["paths"].keys()
