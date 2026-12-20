"""Vérifier le carnet fictif, ses restaurations et les refus HTTP de la démo publique.

Les restaurations et restrictions sont testées depuis l'API, y compris par des chemins
directs indépendants de l'interface. Les données normales doivent rester protégées des
procédures réservées au carnet synthétique.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from pydantic import ValidationError
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.core.config import Settings
from crin_serein.demo.access import DEMO_EMAIL, DEMO_PASSWORD
from crin_serein.demo.models import DemoState
from crin_serein.demo.seed import DEMO_USER_ID, seed_demo
from crin_serein.horses.models import Horse
from crin_serein.horses.photos import normalize_photo
from crin_serein.main import create_app
from tests.auth_support import (
    Mailbox,
    csrf_headers,
    delete_revision,
    login,
    post,
    register_verified,
)
from tests.test_horse_photos import photo
from tests.test_horses import put


@pytest.fixture
def demo_settings(settings: Settings) -> Settings:
    """Activer explicitement l'instance fictive en conservant ses transports fermés."""
    return Settings(
        _env_file=None,
        **{
            **settings.model_dump(),
            "demo_mode": True,
            "account_jobs_enabled": False,
        },
    )


@pytest.fixture
def catalog(database_engine: Engine) -> Engine:
    """Représenter le catalogue de migration dans la seule base SQLite du scénario."""
    with Session(database_engine) as database:
        for code in (
            "marechal",
            "vaccin",
            "dentiste",
            "osteo",
            "vermifuge",
            "veterinaire",
            "cure",
            "autre",
        ):
            database.add(
                CareType(
                    id=uuid5(NAMESPACE_URL, f"crin-serein:care-types:{code}"),
                    code=code,
                    label=code,
                )
            )
        database.commit()
    return database_engine


@pytest.fixture
def demo_client(demo_settings: Settings, catalog: Engine) -> Iterator[TestClient]:
    """Ouvrir la vraie fabrique : le carnet se prépare pendant le démarrage."""
    with TestClient(
        create_app(demo_settings, catalog), headers={"Origin": demo_settings.public_web_url}
    ) as client:
        yield client


def demo_login(client: TestClient) -> None:
    """Utiliser les identifiants publics avec le vrai cookie et le contexte CSRF."""
    response = post(client, "/auth/login", {"email": DEMO_EMAIL, "password": DEMO_PASSWORD})
    assert response.status_code == 200
    assert response.json()["user"]["role"] == "user"
    assert response.json()["terms_acceptance_required"] is False


def test_demo_can_edit_carnet_and_logout(demo_client: TestClient) -> None:
    """Créer, modifier et supprimer un cheval, son soin et son rappel avec le compte public."""
    demo_login(demo_client)
    horses = demo_client.get("/horses").json()["items"]
    assert {horse["name"] for horse in horses} == {"Aurore", "Nimbus", "Praline"}
    history = demo_client.get("/care-events").json()
    assert len(history["items"]) == 25 and history["total"] == 40
    assert demo_client.get("/care-reminders").status_code == 200
    assert "fictives" in demo_client.get("/terms/current").json()["content"]
    created = post(demo_client, "/horses", {"name": "Essai fictif", "birth_year": 2020})
    assert created.status_code == 201
    horse_id = created.json()["id"]
    updated = put(demo_client, created.json(), {"name": "Essai modifié"})
    assert updated.status_code == 200
    care_type_id = demo_client.get("/care-types").json()[0]["id"]
    care_path = f"/horses/{horse_id}/care-events"
    care_payload = {
        "care_type_id": care_type_id,
        "care_date": now_utc().date().isoformat(),
        "notes": "Soin fictif ajouté par le visiteur",
    }
    care = post(demo_client, care_path, care_payload)
    assert care.status_code == 201
    care_url = f"{care_path}/{care.json()['id']}"
    updated_care = demo_client.put(
        care_url,
        json={**care_payload, "notes": "Soin fictif modifié", "revision": care.json()["revision"]},
        headers=csrf_headers(demo_client),
    )
    assert updated_care.status_code == 200
    assert updated_care.json()["notes"] == "Soin fictif modifié"
    reminder_path = f"/horses/{horse_id}/care-reminders"
    due_date = (now_utc().date() + timedelta(days=7)).isoformat()
    reminder_payload = {"care_type_id": care_type_id, "due_date": due_date}
    reminder = post(demo_client, reminder_path, reminder_payload)
    assert reminder.status_code == 201
    reminder_url = f"{reminder_path}/{reminder.json()['id']}"
    updated_date = (now_utc().date() + timedelta(days=14)).isoformat()
    updated_reminder = demo_client.put(
        reminder_url,
        json={
            **reminder_payload,
            "due_date": updated_date,
            "revision": reminder.json()["revision"],
        },
        headers=csrf_headers(demo_client),
    )
    assert updated_reminder.status_code == 200
    assert updated_reminder.json()["due_date"] == updated_date
    # Les deux ajouts ont aussi invalidé la confirmation de la fiche en démo.
    # Sa révision reste ensuite stable pendant les corrections et retraits.
    horse_path = f"/horses/{horse_id}"
    assert delete_revision(demo_client, horse_path, updated.json()["revision"]).status_code == 409
    current_horse = demo_client.get(horse_path)
    for resource, saved in (
        (care_url, updated_care),
        (reminder_url, updated_reminder),
        (horse_path, current_horse),
    ):
        assert delete_revision(demo_client, resource, saved.json()["revision"]).status_code == 204
    assert post(demo_client, "/auth/logout", {}).status_code == 204
    assert demo_client.get("/horses").status_code == 401


@pytest.mark.parametrize(
    "path,payload",
    [
        ("/auth/register", {"email": "personne@example.com"}),
        ("/auth/password-reset/request", {"email": DEMO_EMAIL}),
        ("/auth/password-reset/confirm", {"token": "t" * 43, "password": "Une autre phrase 2026!"}),
        ("/auth/email-verification/request", {"email": DEMO_EMAIL}),
        (
            "/auth/password/change",
            {"current_password": DEMO_PASSWORD, "password": "Une autre phrase 2026!"},
        ),
        (
            "/auth/email-change/request",
            {"email": "autre@example.com", "current_password": DEMO_PASSWORD},
        ),
        ("/auth/account-deletion", {"current_password": DEMO_PASSWORD, "confirmed": True}),
        ("/admin/terms", {"version": "intrus"}),
    ],
)
def test_demo_rejects_personal_routes_even_with_mailbox(
    demo_settings: Settings,
    catalog: Engine,
    path: str,
    payload: dict[str, object],
) -> None:
    """L'interdiction serveur précède les mutations et tout transport email injecté."""
    mailbox = Mailbox()
    with TestClient(
        create_app(demo_settings, catalog, mailbox),
        headers={"Origin": demo_settings.public_web_url},
    ) as client:
        demo_login(client)
        response = post(client, path, payload)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "demo_restricted"
        assert mailbox.messages == []
        assert client.get("/admin/users").status_code == 403
        assert client.get("/auth/me").json()["user"]["email"] == DEMO_EMAIL


def test_reset_is_daily_in_paris_and_restores_deleted_data(
    demo_settings: Settings,
    catalog: Engine,
) -> None:
    """Préserver les essais et la session le même jour, puis restaurer après minuit."""
    before_midnight = datetime(2026, 10, 17, 21, 59, tzinfo=UTC)
    assert seed_demo(catalog, demo_settings, now=before_midnight)
    with Session(catalog) as database:
        horse = database.scalar(select(Horse).order_by(Horse.name))
        assert horse is not None
        horse.name = "Un essai du visiteur"
        database.commit()
    assert not seed_demo(catalog, demo_settings, now=before_midnight + timedelta(seconds=20))
    with Session(catalog) as database:
        assert database.scalar(select(Horse.id).where(Horse.name == "Un essai du visiteur"))
    assert seed_demo(catalog, demo_settings, now=before_midnight + timedelta(minutes=2))
    with Session(catalog) as database:
        assert database.scalar(select(func.count()).select_from(Horse)) == 3
        assert database.scalar(select(func.count()).select_from(CareEvent)) == 40
        assert database.scalar(select(Horse.id).where(Horse.name == "Un essai du visiteur")) is None


def test_seed_refuses_normal_database_without_changing_accounts(
    settings: Settings,
    demo_settings: Settings,
    catalog: Engine,
) -> None:
    """Une activation accidentelle sur une base réelle échoue sans effacer ses données."""
    with pytest.raises(ValueError, match="DEMO_MODE"):
        seed_demo(catalog, settings, force=True)
    with Session(catalog) as database:
        database.add(User(email=DEMO_EMAIL, role="user", is_active=True, created_at=now_utc()))
        database.commit()
    with pytest.raises(ValueError, match="comptes étrangers"):
        seed_demo(catalog, demo_settings, force=True)
    with Session(catalog) as database:
        assert database.scalar(select(func.count()).select_from(User)) == 1
        assert database.get(User, DEMO_USER_ID) is None
        assert database.get(DemoState, 1) is None


def test_demo_does_not_share_the_login_email_quota(demo_client: TestClient) -> None:
    """Onze visites valides du compte partagé ne consomment pas le quota email ordinaire."""
    for _ in range(11):
        demo_login(demo_client)


@pytest.mark.parametrize(
    "overrides",
    [
        {"demo_mode": True},
        {"demo_mode": True, "account_jobs_enabled": False, "email_mode": "local"},
    ],
)
def test_demo_rejects_active_email_or_account_jobs(
    settings: Settings,
    overrides: dict[str, object],
) -> None:
    """Refuser le démarrage avant qu'un parcours annexe puisse envoyer un email."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{**settings.model_dump(), **overrides})


def test_demo_horse_quota_frees_space_after_delete_and_reset(
    demo_client: TestClient, demo_settings: Settings, catalog: Engine
) -> None:
    """Accepter la dernière place, refuser la suivante, puis réutiliser les places libérées."""
    demo_settings.demo_max_horses = 4
    demo_login(demo_client)
    created = post(demo_client, "/horses", {"name": "Dernière place"})
    assert created.status_code == 201
    refused = post(demo_client, "/horses", {"name": "Sans place"})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "demo_horse_limit"
    assert demo_client.get("/horses").json()["total"] == 4
    path = f"/horses/{created.json()['id']}"
    updated = put(demo_client, created.json(), {"name": "Correction"})
    assert updated.status_code == 200
    assert delete_revision(demo_client, path, updated.json()["revision"]).status_code == 204
    assert post(demo_client, "/horses", {"name": "Place libérée"}).status_code == 201
    seed_demo(catalog, demo_settings, force=True)
    assert post(demo_client, "/horses", {"name": "Après restauration"}).status_code == 201


def test_demo_care_quota_keeps_updates_and_deletions_available(
    demo_client: TestClient, demo_settings: Settings
) -> None:
    """Le plafond des soins est commun aux chevaux et n'empêche pas de corriger le carnet."""
    demo_settings.demo_max_care_events = 41
    demo_login(demo_client)
    horses = demo_client.get("/horses").json()["items"]
    care_type = demo_client.get("/care-types").json()[0]["id"]
    payload = {"care_type_id": care_type, "care_date": now_utc().date().isoformat()}
    path = f"/horses/{horses[0]['id']}/care-events"
    created = post(demo_client, path, payload)
    assert created.status_code == 201
    refused = post(demo_client, f"/horses/{horses[1]['id']}/care-events", payload)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "demo_care_limit"
    assert demo_client.get(f"/horses/{horses[1]['id']}").json() == horses[1]
    item = f"{path}/{created.json()['id']}"
    updated = demo_client.put(
        item,
        json={**payload, "notes": "Correction", "revision": created.json()["revision"]},
        headers=csrf_headers(demo_client),
    )
    assert updated.status_code == 200
    assert delete_revision(demo_client, item, updated.json()["revision"]).status_code == 204
    assert post(demo_client, path, payload).status_code == 201
    assert demo_client.get("/care-events").json()["total"] == 41


def test_demo_reminder_quota_combines_individual_and_general_rules(
    demo_client: TestClient, demo_settings: Settings
) -> None:
    """Une règle commune et un rappel individuel consomment le même budget global."""
    demo_settings.demo_max_reminders = 8
    demo_login(demo_client)
    horse = demo_client.get("/horses").json()["items"][0]
    care_type = demo_client.get("/care-types").json()[0]["id"]
    path = f"/horses/{horse['id']}/care-reminders"
    payload = {"care_type_id": care_type, "due_date": now_utc().date().isoformat()}
    created = post(demo_client, path, payload)
    assert created.status_code == 201
    general = {"care_type_id": care_type, "frequency_interval": 1, "frequency_unit": "months"}
    refused = post(demo_client, "/care-reminders/automatic", general)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "demo_reminder_limit"
    item = f"{path}/{created.json()['id']}"
    assert delete_revision(demo_client, item, created.json()["revision"]).status_code == 204
    shared = post(demo_client, "/care-reminders/automatic", general)
    assert shared.status_code == 200
    current = demo_client.get(f"/horses/{horse['id']}").json()
    refused = post(demo_client, path, payload)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "demo_reminder_limit"
    assert demo_client.get(f"/horses/{horse['id']}").json() == current
    shared_path = f"/care-reminders/general/{shared.json()['rule']['id']}"
    updated = demo_client.put(
        shared_path,
        json={**general, "frequency_interval": 2, "revision": shared.json()["rule"]["revision"]},
        headers=csrf_headers(demo_client),
    )
    assert updated.status_code == 200
    revision = updated.json()["rule"]["revision"]
    assert delete_revision(demo_client, shared_path, revision).status_code == 204
    assert post(demo_client, path, payload).status_code == 201


def test_demo_photo_budget_counts_stored_bytes_and_preserves_failed_changes(
    demo_client: TestClient, demo_settings: Settings
) -> None:
    """Déduire la photo remplacée, préserver les refus et libérer l'espace après retrait."""
    image = photo(size=(16, 16))
    normalized = normalize_photo(image)
    assert normalized is not None
    demo_settings.demo_max_photo_bytes = 2 * len(normalized)
    demo_login(demo_client)
    horses = demo_client.get("/horses").json()["items"]

    def replace(index: int, include_photo: bool = True) -> Response:
        """Reprendre la révision confirmée à la sauvegarde précédente."""
        payload = {"name": horses[index]["name"]}
        if include_photo:
            payload["photo"] = image
        response = put(demo_client, horses[index], payload)
        if response.status_code == 200:
            horses[index] = response.json()
        return response

    assert replace(0).status_code == 200
    assert replace(1).status_code == 200
    refused = post(demo_client, "/horses", {"name": "Refusé", "photo": image})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "demo_photo_limit"
    path = f"/horses/{horses[2]['id']}"
    refused = put(demo_client, horses[2], {"name": "Ne pas conserver", "photo": image})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "demo_photo_limit"
    assert demo_client.get(path).json()["name"] == horses[2]["name"]
    assert demo_client.get(path).json()["photo_url"] is None
    assert replace(0).status_code == 200
    assert replace(0, include_photo=False).status_code == 200
    assert demo_client.get("/horses").json()["total"] == 3
    assert (
        put(demo_client, horses[0], {"name": horses[0]["name"], "photo": None}).status_code == 200
    )
    assert replace(2).status_code == 200


def test_demo_write_limit_survives_login_and_keeps_reads_and_other_visitors(
    demo_client: TestClient, demo_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cumuler les méthodes par IP, puis permettre une nouvelle fenêtre sans bloquer les GET."""
    demo_settings.demo_write_limit = 2
    instant = now_utc()
    monkeypatch.setattr("crin_serein.demo.limits.now_utc", lambda: instant)
    demo_login(demo_client)
    created = post(demo_client, "/horses", {"name": "Essai"})
    assert created.status_code == 201
    path = f"/horses/{created.json()['id']}"
    updated = put(demo_client, created.json(), {"name": "Correction"})
    assert updated.status_code == 200
    refused = delete_revision(demo_client, path, updated.json()["revision"])
    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == "60"
    assert refused.json()["error"]["code"] == "demo_write_limited"
    assert demo_client.get("/horses").status_code == 200
    demo_login(demo_client)
    assert post(demo_client, "/horses", {"name": "Même IP"}).status_code == 429
    other = TestClient(
        demo_client.app,
        client=("203.0.113.2", 50000),
        headers={"Origin": demo_settings.public_web_url},
    )
    try:
        other.cookies.update(demo_client.cookies)
        assert delete_revision(other, path, updated.json()["revision"]).status_code == 204
    finally:
        other.close()
    instant += timedelta(seconds=61)
    assert post(demo_client, "/horses", {"name": "Fenêtre suivante"}).status_code == 201


def test_demo_failed_writes_still_count_without_weakening_csrf(
    demo_client: TestClient, demo_settings: Settings
) -> None:
    """Un refus de capacité consomme le quota ; une requête sans CSRF reste interdite."""
    demo_settings.demo_max_horses = 3
    demo_settings.demo_write_limit = 1
    demo_login(demo_client)
    assert post(demo_client, "/horses", {"name": "Carnet plein"}).status_code == 409
    assert demo_client.post("/horses", json={"name": "Sans CSRF"}).status_code == 403
    assert post(demo_client, "/horses", {"name": "Essai répété"}).status_code == 429
    assert demo_client.get("/horses").json()["total"] == 3


def test_normal_accounts_ignore_demo_capacity_and_frequency(
    auth_client: TestClient, mailbox: Mailbox
) -> None:
    """Les nouveaux réglages ne plafonnent pas les carnets de l'application ordinaire."""
    assert isinstance(auth_client.app, FastAPI)
    configuration: Settings = auth_client.app.state.settings
    configuration.demo_max_horses = 3
    configuration.demo_max_photo_bytes = 1
    configuration.demo_write_limit = 1
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    for index in range(4):
        created = post(
            auth_client, "/horses", {"name": f"Cheval {index}", "photo": photo(size=(16, 16))}
        )
        assert created.status_code == 201
    assert auth_client.get("/horses").json()["total"] == 4
