"""Vérifier le carnet fictif, ses restaurations et les refus HTTP de la démo publique."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

import pytest
from fastapi.testclient import TestClient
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
from crin_serein.main import create_app
from tests.auth_support import Mailbox, csrf_headers, post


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
    updated = demo_client.put(
        f"/horses/{horse_id}", json={"name": "Essai modifié"}, headers=csrf_headers(demo_client)
    )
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
        json={**care_payload, "notes": "Soin fictif modifié"},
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
        json={**reminder_payload, "due_date": updated_date},
        headers=csrf_headers(demo_client),
    )
    assert updated_reminder.status_code == 200
    assert updated_reminder.json()["due_date"] == updated_date
    for resource in (care_url, reminder_url):
        assert (
            demo_client.delete(
                resource,
                headers={**csrf_headers(demo_client), "Content-Type": "application/json"},
            ).status_code
            == 204
        )
    assert (
        demo_client.delete(
            f"/horses/{horse_id}",
            headers={
                **csrf_headers(demo_client),
                "Content-Type": "application/json",
            },
        ).status_code
        == 204
    )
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
