"""Vérifier les parcours chevaux par les véritables routes HTTP et sessions.

Chaque scénario utilise une base SQLite en mémoire et des comptes fictifs. Les
tests PostgreSQL complètent ces contrats pour les migrations et contraintes SQL.
Les refus vérifient aussi la persistance : une erreur ne doit rien enregistrer.

La précision de naissance et les champs facultatifs sont contrôlés après lecture de la
fiche sauvegardée. L'accès par identifiant direct est exercé avec plusieurs comptes pour
vérifier que les listes ne sont pas l'unique frontière de confidentialité.
"""

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crin_serein.auth.models import AuthSession, User
from crin_serein.auth.security import now_utc
from crin_serein.core.config import Settings
from crin_serein.horses.models import Horse
from tests.auth_support import (
    Mailbox,
    assert_protected_delete,
    csrf_headers,
    delete_revision,
    login,
    post,
    register_verified,
)


@pytest.fixture
def horse_client(auth_client: TestClient, mailbox: Mailbox) -> TestClient:
    """Ouvrir un compte vérifié par les mêmes échanges que l'application web."""
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    return auth_client


def put(client: TestClient, horse: dict[str, Any], payload: dict[str, Any]) -> Response:
    """Soumettre la révision du brouillon et le CSRF courant."""
    return client.put(
        f"/horses/{horse['id']}",
        json={**payload, "revision": horse["revision"]},
        headers=csrf_headers(client),
    )


def delete_horse(client: TestClient, horse: dict[str, Any]) -> Response:
    """Garder ensemble l'identifiant et la révision de la fiche consultée."""
    return delete_revision(client, f"/horses/{horse['id']}", horse["revision"])


def test_delete_removes_only_the_owned_horse(
    horse_client: TestClient, database_engine: Engine
) -> None:
    """Confirmer sans corps et conserver les homonymes et le compte du responsable."""
    first = post(horse_client, "/horses", {"name": "Serein"}).json()
    second = post(horse_client, "/horses", {"name": "Serein"}).json()
    result = delete_horse(horse_client, first)
    assert result.status_code == 204 and result.content == b""
    assert result.headers["Cache-Control"] == "no-store"
    assert horse_client.get("/horses").json()["items"] == [second]
    assert horse_client.get(f"/horses/{first['id']}").status_code == 404
    assert delete_horse(horse_client, first).status_code == 404
    assert horse_client.get("/auth/me").status_code == 200
    with Session(database_engine) as database:
        assert database.get(Horse, UUID(first["id"])) is None
        assert database.get(Horse, UUID(second["id"])) is not None


def test_failed_delete_commit_keeps_the_horse(
    horse_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un commit refusé ne doit ni effacer la fiche ni annoncer un succès HTTP."""
    horse = post(horse_client, "/horses", {"name": "Serein"}).json()
    commit = Session.commit

    def fail_delete_commit(database: Session) -> None:
        """Laisser les contrôles de session fonctionner et refuser seulement l'effacement."""
        # Le DELETE conditionnel a déjà été exécuté, hors de la file ORM des suppressions.
        if database.get(Horse, UUID(horse["id"])) is None:
            raise SQLAlchemyError("détail SQL privé")
        commit(database)

    monkeypatch.setattr(Session, "commit", fail_delete_commit)
    result = delete_horse(horse_client, horse)
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "service_unavailable"
    assert "SQL privé" not in result.text
    assert horse_client.get(f"/horses/{horse['id']}").json() == horse


def test_complete_horse_journey(horse_client: TestClient, database_engine: Engine) -> None:
    """Ajouter, relire, modifier et effacer les champs facultatifs après confirmation."""
    assert horse_client.get("/horses").json()["items"] == []
    result = post(
        horse_client,
        "/horses",
        {
            "name": "  Serein  ",
            "birth_date": "2015-04-12",
            "sex": "gelding",
            "breed": " Selle français ",
            "notes": "  Premier paragraphe.\r\nSecond paragraphe.  ",
        },
    )
    assert result.status_code == 201
    horse = result.json()
    horse_id = horse["id"]
    assert result.headers["Location"] == f"/horses/{horse_id}"
    assert horse["name"] == "Serein" and horse["breed"] == "Selle français"
    assert horse["notes"] == "Premier paragraphe.\nSecond paragraphe."
    assert "owner_id" not in horse
    assert horse_client.get(f"/horses/{horse_id}").json() == horse
    assert horse_client.get("/horses").json()["items"] == [horse]
    updated = put(horse_client, horse, {"name": "Serein du pré", "birth_year": 2015}).json()
    assert UUID(updated["revision"]) != UUID(horse["revision"])
    assert updated["birth_date"] is None and updated["birth_year"] == 2015
    assert updated["breed"] is updated["sex"] is updated["notes"] is None
    assert updated["created_at"] == horse["created_at"]
    assert updated["updated_at"] >= horse["updated_at"]
    assert horse_client.get(f"/horses/{horse_id}").json() == updated
    assert horse_client.get("/horses").json()["items"] == [updated]
    with Session(database_engine) as database:
        saved = database.scalar(select(Horse).where(Horse.name == "Serein du pré"))
        owner = database.scalar(select(User).where(User.email == "laura@example.com"))
        assert saved is not None and owner is not None and saved.owner_id == owner.id
    assert (
        put(horse_client, updated, {"name": "Serein", "birth_year": None}).json()["birth_year"]
        is None
    )


def test_stale_horse_draft_cannot_erase_a_saved_change(horse_client: TestClient) -> None:
    """Refuser les anciennes valeurs d'un autre brouillon et permettre la reprise."""
    original = post(horse_client, "/horses", {"name": "Serein", "notes": "Avant"}).json()
    path = f"/horses/{original['id']}"
    saved = put(horse_client, original, {"name": "Serein du pré", "notes": "Avant"})
    assert saved.status_code == 200

    refused = put(horse_client, original, {"name": "Serein", "notes": "Note du brouillon"})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "horse_revision_conflict"
    assert_protected_delete(horse_client, path, original["revision"], "horse_revision_conflict")
    current = horse_client.get(path).json()
    assert current == saved.json()

    resumed = put(horse_client, current, {"name": current["name"], "notes": "Note relue"})
    assert resumed.status_code == 200
    assert resumed.json()["name"] == "Serein du pré"
    assert resumed.json()["notes"] == "Note relue"


def test_update_requires_a_valid_revision(horse_client: TestClient) -> None:
    """Bloquer une écriture qui n'est pas liée à une révision UUID de la fiche."""
    horse = post(horse_client, "/horses", {"name": "Serein"}).json()
    path = f"/horses/{horse['id']}"
    headers = csrf_headers(horse_client)
    for fields in ({}, {"revision": "invalide"}):
        response = horse_client.put(path, json={"name": "Refusé", **fields}, headers=headers)
        assert response.status_code == 422
        assert response.json()["error"]["fields"] == ["revision"]
    assert horse_client.get(path).json() == horse


def test_names_can_repeat_and_empty_fields_become_null(horse_client: TestClient) -> None:
    """Distinguer deux homonymes par UUID et autoriser une fiche minimale."""
    first = post(horse_client, "/horses", {"name": "Serein", "breed": " ", "notes": " "}).json()
    second = post(horse_client, "/horses", {"name": "Serein"}).json()
    assert first["id"] != second["id"]
    assert first["breed"] is first["notes"] is None
    assert len(horse_client.get("/horses").json()["items"]) == 2


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"name": " "},
        {"name": "x" * 101},
        {"name": "Serein\nDu pré"},
        {"name": "Serein", "sex": "unknown"},
        {"name": "Serein", "breed": "x" * 101},
        {"name": "Serein", "notes": "x" * 5001},
        {"name": "Serein", "notes": "texte\x00privé"},
        {"name": "Serein", "birth_date": "2015-02-30"},
        {"name": "Serein", "birth_date": "2999-01-01"},
        {"name": "Serein", "birth_date": "2015-04-12T00:00:00Z"},
        {"name": "Serein", "birth_date": 1234567890},
        {"name": "Serein", "birth_year": 0},
        {"name": "Serein", "birth_year": True},
        {"name": "Serein", "birth_year": "2015"},
        {"name": "Serein", "birth_year": now_utc().year + 1},
        {"name": "Serein", "birth_date": "2015-04-12", "birth_year": 2015},
        {"name": "Serein", "owner_id": str(uuid4())},
        {"name": "Serein", "id": str(uuid4())},
    ],
)
def test_invalid_horse_never_persists(horse_client: TestClient, payload: dict[str, Any]) -> None:
    """Refuser chaque contrat invalide avec une enveloppe sans valeurs de saisie."""
    response = post(horse_client, "/horses", payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert "Serein" not in response.text and "privé" not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert horse_client.get("/horses").json()["items"] == []


def test_another_account_cannot_read_modify_delete_or_claim_horse(
    horse_client: TestClient, mailbox: Mailbox, settings: Settings
) -> None:
    """Exercer un identifiant saisi directement et le refus d'un transfert par PUT."""
    horse = post(horse_client, "/horses", {"name": "Serein"}).json()
    with TestClient(horse_client.app, headers={"Origin": settings.public_web_url}) as other:
        register_verified(other, mailbox, "autre@example.com")
        assert login(other, "autre@example.com").status_code == 200
        assert other.get("/horses").json()["items"] == []
        missing = other.get(f"/horses/{uuid4()}")
        forbidden = other.get(f"/horses/{horse['id']}")
        assert forbidden.status_code == missing.status_code == 404
        assert forbidden.json() == missing.json()
        assert put(other, horse, {"name": "Volé"}).status_code == 404
        missing_delete = delete_revision(other, f"/horses/{uuid4()}", horse["revision"])
        forbidden_delete = delete_horse(other, horse)
        assert forbidden_delete.status_code == missing_delete.status_code == 404
        assert forbidden_delete.json() == missing_delete.json()
        owner_id = other.get("/auth/me").json()["user"]["id"]
        assert (
            put(horse_client, horse, {"name": "Transféré", "owner_id": owner_id}).status_code == 422
        )
        assert horse_client.get(f"/horses/{horse['id']}").json() == horse


def test_mutations_require_current_csrf_and_json(horse_client: TestClient) -> None:
    """Refuser une origine étrangère et un jeton absent avant toute écriture."""
    horse = post(horse_client, "/horses", {"name": "Serein"}).json()
    for method, path in (
        ("POST", "/horses"),
        ("PUT", f"/horses/{horse['id']}"),
        ("DELETE", f"/horses/{horse['id']}"),
    ):
        assert horse_client.request(method, path, json={"name": "Refusé"}).status_code == 403
        assert (
            horse_client.request(
                method,
                path,
                json={"name": "Refusé"},
                headers={**csrf_headers(horse_client), "Origin": "https://autre.example.com"},
            ).status_code
            == 403
        )
        assert (
            horse_client.request(
                method,
                path,
                content="name=Refusé",
                headers={
                    **csrf_headers(horse_client),
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            ).status_code
            == 415
        )
    assert horse_client.get("/horses").json()["items"] == [horse]


def test_absent_expired_and_revoked_sessions_are_rejected(
    auth_client: TestClient, mailbox: Mailbox, database_engine: Engine
) -> None:
    """Vérifier l'expiration sur les cinq opérations sans attendre une heure."""
    assert auth_client.get("/horses").status_code == 401
    assert post(auth_client, "/horses", {"name": "Serein"}).status_code == 401
    assert delete_revision(auth_client, f"/horses/{uuid4()}", str(uuid4())).status_code == 401
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    horse = post(auth_client, "/horses", {"name": "Serein"}).json()
    headers = csrf_headers(auth_client)
    with Session(database_engine) as database:
        current = database.scalar(select(AuthSession).where(AuthSession.user_id.is_not(None)))
        assert current is not None
        current.last_seen_at = now_utc() - timedelta(hours=2)
        database.commit()
    assert auth_client.get("/horses").status_code == 401
    assert auth_client.get(f"/horses/{horse['id']}").status_code == 401
    # Le client web prépare d'abord un contexte CSRF neuf après l'expiration :
    # CurrentUser doit alors refuser les écritures privées avec unauthenticated.
    assert headers != csrf_headers(auth_client)
    assert post(auth_client, "/horses", {"name": "Refusé"}).status_code == 401
    assert put(auth_client, horse, {"name": "Refusé"}).status_code == 401
    assert delete_horse(auth_client, horse).status_code == 401
    assert login(auth_client).status_code == 200
    assert post(auth_client, "/auth/logout", {}).status_code == 204
    assert auth_client.get(f"/horses/{horse['id']}").status_code == 401
    assert delete_horse(auth_client, horse).status_code == 401


def test_failed_commit_does_not_confirm_or_persist(
    horse_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simuler une panne au commit métier sans perturber le contrôle de session."""
    commit = Session.commit

    def fail_horse_commit(database: Session) -> None:
        """Laisser les échanges de session fonctionner et refuser la nouvelle fiche."""
        if any(isinstance(item, Horse) for item in database.new):
            raise SQLAlchemyError("détail SQL privé à ne pas exposer")
        commit(database)

    monkeypatch.setattr(Session, "commit", fail_horse_commit)
    response = post(horse_client, "/horses", {"name": "Serein"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "service_unavailable"
    assert "SQL privé" not in response.text
    assert horse_client.get("/horses").json()["items"] == []
