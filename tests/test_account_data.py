"""Exercer l'export privé, la fermeture immédiate et les échéances reprises après panne.

Les scénarios manipulent une base éphémère et une boîte fictive. Aucun email réel,
compte local ou sauvegarde de l'utilisateur n'est consulté ou modifié.

Les assertions portent sur le contenu portable de l'archive, la révocation immédiate et
la conservation des échéances. Les erreurs de remise et le préavis sont exercés
séparément de la purge, pour vérifier qu'un refus ou un arrêt ne raccourcit pas le délai
annoncé.
"""

import io
import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crin_serein.auth.deletion import erase_account, process_account_deletions
from crin_serein.auth.models import AccountErasure, AccountToken, AuthSession, User
from crin_serein.auth.security import as_utc, now_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.core.config import Settings
from crin_serein.horses.models import Horse
from crin_serein.main import create_app
from crin_serein.reminders.models import CareReminder, GeneralCareReminder
from crin_serein.terms.models import TermsAcceptance, TermsVersion
from scripts.account_deletions import export_registry, replay_registry
from scripts.set_user_role import set_user_role
from tests.auth_support import PASSWORD, Mailbox, csrf_headers, login, post, register_verified


@pytest.fixture
def carnet(auth_client: TestClient, mailbox: Mailbox, database_engine: Engine) -> UUID:
    """Créer deux carnets distincts, dont un seul appartient au compte connecté."""
    register_verified(auth_client, mailbox)
    owner_id = UUID(login(auth_client).json()["user"]["id"])
    now = now_utc()
    with Session(database_engine) as database:
        other = User(id=uuid4(), email="autre@example.com", is_active=True, created_at=now)
        care_type = CareType(id=uuid4(), code="vaccin", label="Vaccin")
        database.add_all([other, care_type])
        database.flush()
        for user_id, name in ((owner_id, "=1+1"), (other.id, "Carnet étranger")):
            horse = Horse(
                id=uuid4(),
                owner_id=user_id,
                name=name,
                notes="Notes privées",
                created_at=now,
                updated_at=now,
            )
            database.add(horse)
            database.flush()
            database.add_all(
                [
                    CareEvent(
                        horse_id=horse.id,
                        care_type_id=care_type.id,
                        care_date=now.date(),
                        professional="Camille",
                        product="Produit",
                        notes="Une note\nDeux lignes",
                        price=Decimal("0.10"),
                        created_at=now,
                        updated_at=now,
                    ),
                    CareReminder(
                        horse_id=horse.id,
                        care_type_id=care_type.id,
                        automatic=False,
                        due_date=now.date(),
                        created_at=now,
                        updated_at=now,
                    ),
                    GeneralCareReminder(
                        owner_id=user_id,
                        care_type_id=care_type.id,
                        frequency_interval=1,
                        frequency_unit="years",
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )
        database.commit()
    return owner_id


def request_deletion(client: TestClient) -> datetime:
    """Lire la date réellement confirmée par la demande, jamais une horloge du navigateur."""
    response = post(
        client, "/auth/account-deletion", {"current_password": PASSWORD, "confirmed": True}
    )
    assert response.status_code == 202, response.text
    assert response.headers["Cache-Control"] == "no-store"
    requested = datetime.fromisoformat(response.json()["requested_at"])
    assert datetime.fromisoformat(response.json()["scheduled_at"]) == requested + timedelta(days=7)
    return requested


def test_export_preserves_cents_and_text_without_other_accounts_or_secrets(
    auth_client: TestClient,
    carnet: UUID,
    database_engine: Engine,
) -> None:
    """Vérifier le ZIP réel, le périmètre complet, les références et la protection CSV."""
    response = post(auth_client, "/auth/data-export", {"current_password": PASSWORD})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["Cache-Control"] == "no-store"
    assert "attachment" in response.headers["Content-Disposition"]
    with ZipFile(io.BytesIO(response.content)) as archive:
        data = json.loads(archive.read("donnees.json"))
        text = archive.read("donnees.json").decode()
        assert data["compte"]["id"] == str(carnet)
        assert len(data["chevaux"]) == len(data["soins"]) == len(data["rappels"]) == 1
        assert len(data["reglages_rappels"]) == len(data["acceptations_cgu"]) == 1
        assert data["chevaux"][0]["name"] == "=1+1"
        assert data["soins"][0]["price"] == "0.10"
        assert data["soins"][0]["notes"] == "Une note\nDeux lignes"
        assert data["textes_cgu"][0]["content"] == "CGU fictives réservées aux tests."
        assert "'=1+1" in archive.read("chevaux.csv").decode("utf-8-sig")
        assert "0.10" in archive.read("soins.csv").decode("utf-8-sig")
        assert all(
            value not in text
            for value in (
                "autre@example.com",
                "Carnet étranger",
                "password_hash",
                "token_hash",
                "csrf_token",
                PASSWORD,
                "$argon2",
            )
        )
    with Session(database_engine) as database:
        assert database.scalar(select(func.count()).select_from(User)) == 2


@pytest.mark.parametrize("path", ["/auth/data-export", "/auth/account-deletion"])
def test_sensitive_actions_require_owner_csrf_password_and_strict_confirmation(
    auth_client: TestClient,
    mailbox: Mailbox,
    database_engine: Engine,
    path: str,
) -> None:
    """Un refus ne ferme aucune session et ne crée aucune demande de suppression."""
    payload = {
        "current_password": PASSWORD,
        **({"confirmed": True} if path.endswith("deletion") else {}),
    }
    assert post(auth_client, path, payload).status_code == 401
    register_verified(auth_client, mailbox)
    login(auth_client)
    assert auth_client.post(path, json=payload).status_code == 403
    assert (
        post(auth_client, path, {**payload, "current_password": "secret-refuse"}).status_code == 403
    )
    assert post(auth_client, path, {**payload, "user_id": str(uuid4())}).status_code == 422
    if path.endswith("deletion"):
        for value in (False, "true", 1, None):
            assert post(auth_client, path, {**payload, "confirmed": value}).status_code == 422
    assert auth_client.get("/auth/me").status_code == 200
    with Session(database_engine) as database:
        user = database.scalar(select(User))
        assert user is not None and user.is_active and user.deletion_requested_at is None


def test_refused_terms_do_not_block_export_summary_or_deletion(
    auth_client: TestClient,
    carnet: UUID,
    database_engine: Engine,
) -> None:
    """Les droits sur les données restent disponibles après refus des nouvelles CGU."""
    with Session(database_engine) as database:
        database.execute(delete(TermsAcceptance).where(TermsAcceptance.user_id == carnet))
        database.commit()
    assert auth_client.get("/horses").status_code == 403
    summary = auth_client.get("/auth/account-data")
    assert summary.status_code == 200
    assert summary.json() == {
        "horses": 1,
        "care_events": 1,
        "reminders": 1,
        "general_reminders": 1,
        "deletion_delay_days": 7,
        "reminder_hours_before": 24,
        "support_email": "support@crin-serein.test",
    }
    assert post(auth_client, "/auth/data-export", {"current_password": PASSWORD}).status_code == 200
    request_deletion(auth_client)


def test_deletion_closes_access_before_reminder_and_atomic_purge(
    auth_client: TestClient,
    carnet: UUID,
    mailbox: Mailbox,
    settings: Settings,
    database_engine: Engine,
) -> None:
    """Conserver le carnet sept jours, rappeler puis effacer seulement ce compte et son carnet."""
    # Le second navigateur ne redémarre pas le cycle de vie du moteur partagé.
    other_browser = TestClient(
        create_app(settings, database_engine, mailbox), headers={"Origin": settings.public_web_url}
    )
    try:
        assert login(other_browser).status_code == 200
        post(other_browser, "/auth/password-reset/request", {"email": "laura@example.com"})
        old_reset = mailbox.token()
        old_cookie = other_browser.cookies[settings.auth_cookie_name]
        requested = request_deletion(auth_client)
        assert settings.auth_cookie_name not in auth_client.cookies
        assert other_browser.get("/auth/me").status_code == 401
        assert login(auth_client).status_code == 401
        assert (
            post(
                auth_client,
                "/auth/password-reset/confirm",
                {"token": old_reset, "password": PASSWORD},
            ).status_code
            == 400
        )
        other_browser.cookies.set(settings.auth_cookie_name, old_cookie)
        assert other_browser.get("/horses").status_code == 401
    finally:
        other_browser.close()
    with Session(database_engine) as database:
        user = database.get(User, carnet)
        assert user is not None and not user.is_active
        assert (
            database.scalar(select(func.count()).select_from(Horse).where(Horse.owner_id == carnet))
            == 1
        )
        assert all(
            row.revoked_at is not None
            for row in database.scalars(select(AuthSession).where(AuthSession.user_id == carnet))
        )
        assert all(
            row.used_at is not None
            for row in database.scalars(select(AccountToken).where(AccountToken.user_id == carnet))
        )
        assert user.deletion_notice_sent_at is not None
    mailbox.messages.clear()
    process_account_deletions(database_engine, settings, mailbox, requested + timedelta(days=6))
    assert len(mailbox.messages) == 1 and "Rappel" in mailbox.messages[0][1]
    assert settings.account_support_email in mailbox.messages[0][2]
    with Session(database_engine) as database:
        user = database.get(User, carnet)
        assert user is not None and user.deletion_scheduled_at is not None
        deadline = as_utc(user.deletion_scheduled_at)
    process_account_deletions(
        database_engine, settings, mailbox, deadline - timedelta(microseconds=1)
    )
    assert len(mailbox.messages) == 1
    process_account_deletions(database_engine, settings, mailbox, deadline)
    with Session(database_engine) as database:
        assert database.get(User, carnet) is None
        for model in (User, Horse, CareEvent, CareReminder, GeneralCareReminder):
            assert database.scalar(select(func.count()).select_from(model)) == 1
        assert database.scalar(select(func.count()).select_from(TermsAcceptance)) == 0
        assert database.scalar(select(func.count()).select_from(TermsVersion)) == 1
        assert database.scalar(select(func.count()).select_from(CareType)) == 1
        erased = database.get(AccountErasure, carnet)
        assert erased is not None and as_utc(erased.expires_at) == deadline + timedelta(days=30)
    register_verified(auth_client, mailbox)
    assert UUID(login(auth_client).json()["user"]["id"]) != carnet
    assert auth_client.get("/horses").json()["items"] == []


def test_failed_emails_are_retried_and_late_reminder_leaves_24_hours(
    auth_client: TestClient,
    carnet: UUID,
    mailbox: Mailbox,
    settings: Settings,
    database_engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Une panne après confirmation ne réactive rien et ne provoque aucun effacement silencieux."""
    with patch.object(mailbox, "send", side_effect=RuntimeError("secret laura@example.com")):
        requested = request_deletion(auth_client)
    assert "laura@example.com" not in caplog.text and "secret" not in caplog.text
    with Session(database_engine) as database:
        user = database.get(User, carnet)
        assert user is not None and user.deletion_notice_sent_at is None
    process_account_deletions(database_engine, settings, mailbox, requested + timedelta(hours=1))
    with patch.object(mailbox, "send", side_effect=RuntimeError("SMTP en panne")):
        process_account_deletions(database_engine, settings, mailbox, requested + timedelta(days=7))
    with Session(database_engine) as database:
        user = database.get(User, carnet)
        assert user is not None and user.deletion_reminder_sent_at is None
    late = requested + timedelta(days=8)
    process_account_deletions(database_engine, settings, mailbox, late)
    with Session(database_engine) as database:
        user = database.get(User, carnet)
        assert user is not None and user.deletion_scheduled_at is not None
        assert as_utc(user.deletion_scheduled_at) >= late + timedelta(hours=24)
        deadline = as_utc(user.deletion_scheduled_at)
    process_account_deletions(database_engine, settings, mailbox, deadline - timedelta(seconds=1))
    with Session(database_engine) as database:
        assert database.get(User, carnet) is not None
    process_account_deletions(database_engine, settings, mailbox, deadline)
    with Session(database_engine) as database:
        assert database.get(User, carnet) is None


def test_cancellation_requires_admin_and_does_not_reopen_old_sessions(
    auth_client: TestClient,
    carnet: UUID,
    mailbox: Mailbox,
    settings: Settings,
    database_engine: Engine,
) -> None:
    """La réactivation ordinaire ne court-circuite pas l'annulation dédiée après un mail vérifié."""
    with TestClient(
        create_app(settings, database_engine, mailbox), headers={"Origin": settings.public_web_url}
    ) as admin:
        register_verified(admin, mailbox, "admin@example.com")
        login(admin, "admin@example.com")
        set_user_role(database_engine, "admin@example.com", "admin")
        old_cookie = auth_client.cookies[settings.auth_cookie_name]
        requested = request_deletion(auth_client)
        path = f"/admin/users/{carnet}/deletion/cancel"
        assert post(auth_client, path, {}).status_code == 401
        assert admin.post(path, json={}).status_code == 403
        assert (
            admin.put(
                f"/admin/users/{carnet}",
                json={"role": "user", "is_active": True},
                headers=csrf_headers(admin),
            ).status_code
            == 409
        )
        row = next(
            row for row in admin.get("/admin/users").json()["items"] if row["id"] == str(carnet)
        )
        assert row["deletion_scheduled_at"] is not None and not row["is_active"]
        saved = post(admin, path, {})
        assert saved.status_code == 200 and saved.json()["is_active"]
        assert saved.json()["deletion_scheduled_at"] is None
        assert post(admin, path, {}).status_code == 409
        auth_client.cookies.set(settings.auth_cookie_name, old_cookie)
        assert auth_client.get("/auth/me").status_code == 401
        auth_client.cookies.clear()
        assert login(auth_client).status_code == 200
        assert len(auth_client.get("/horses").json()["items"]) == 1
        process_account_deletions(database_engine, settings, mailbox, requested + timedelta(days=9))
        with Session(database_engine) as database:
            assert database.get(User, carnet) is not None


def test_last_admin_is_preserved_and_purge_rolls_back_on_failure(
    auth_client: TestClient,
    carnet: UUID,
    mailbox: Mailbox,
    settings: Settings,
    database_engine: Engine,
) -> None:
    """Protéger le dernier administrateur et ne jamais laisser un demi-carnet après une panne."""
    set_user_role(database_engine, "laura@example.com", "admin")
    response = post(
        auth_client, "/auth/account-deletion", {"current_password": PASSWORD, "confirmed": True}
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "last_admin_required"
    set_user_role(database_engine, "laura@example.com", "user")
    requested = request_deletion(auth_client)
    process_account_deletions(database_engine, settings, mailbox, requested + timedelta(days=6))

    def failing_purge(database: Session, user_id: UUID) -> None:
        """Échouer après les DELETE pour vérifier le rollback réel de la transaction."""
        erase_account(database, user_id)
        raise SQLAlchemyError("Panne fictive après effacement")

    with patch("crin_serein.auth.deletion.erase_account", failing_purge):
        process_account_deletions(database_engine, settings, mailbox, requested + timedelta(days=8))
    with Session(database_engine) as database:
        assert database.get(User, carnet) is not None
        assert (
            database.scalar(select(func.count()).select_from(Horse).where(Horse.owner_id == carnet))
            == 1
        )
        assert database.scalar(select(func.count()).select_from(CareEvent)) == 2
        assert database.get(AccountErasure, carnet) is None


def test_erasure_registry_prevents_restoring_deleted_uuid(
    auth_client: TestClient,
    carnet: UUID,
    mailbox: Mailbox,
    settings: Settings,
    database_engine: Engine,
    tmp_path: Path,
) -> None:
    """Réappliquer l'effacement d'un compte restauré sans toucher à un autre UUID."""
    requested = request_deletion(auth_client)
    process_account_deletions(database_engine, settings, mailbox, requested + timedelta(days=6))
    process_account_deletions(database_engine, settings, mailbox, requested + timedelta(days=8))
    destination = tmp_path / "registre.json"
    export_registry(database_engine, destination)
    assert "laura@example.com" not in destination.read_text()
    with Session(database_engine) as database:
        database.add(User(id=carnet, email="restaure@example.com", created_at=now_utc()))
        database.commit()
    assert replay_registry(database_engine, destination) == 1
    assert replay_registry(database_engine, destination) == 0
    with Session(database_engine) as database:
        assert database.get(User, carnet) is None
        assert database.scalar(select(func.count()).select_from(User)) == 1


@pytest.mark.parametrize("action", ["notice", "reminder", "purge"])
def test_waiting_deletions_do_not_starve_due_actions(
    database_engine: Engine, settings: Settings, mailbox: Mailbox, action: str
) -> None:
    """Cent comptes déjà avertis ne doivent pas occuper le lot sans travail à faire."""
    instant = now_utc()
    with Session(database_engine) as database:
        database.add_all(
            User(
                email=f"deja-averti-{index}@example.com",
                created_at=instant - timedelta(days=30),
                is_active=False,
                deletion_requested_at=instant - timedelta(days=6, hours=1),
                deletion_scheduled_at=instant + timedelta(hours=23),
                deletion_notice_sent_at=instant - timedelta(days=6, hours=1),
                deletion_reminder_sent_at=instant - timedelta(hours=1),
            )
            for index in range(100)
        )
        due = User(
            email="action-due@example.com",
            created_at=instant - timedelta(days=30),
            is_active=False,
            deletion_requested_at=instant - timedelta(days=7),
            deletion_scheduled_at=instant + timedelta(days=7)
            if action == "notice"
            else instant + timedelta(hours=24)
            if action == "reminder"
            else instant,
            deletion_notice_sent_at=None if action == "notice" else instant - timedelta(days=6),
            deletion_reminder_sent_at=instant - timedelta(hours=24) if action == "purge" else None,
        )
        database.add(due)
        database.commit()
        identity = due.id
    assert process_account_deletions(database_engine, settings, mailbox, instant) == 1
    assert len(mailbox.messages) == (0 if action == "purge" else 1)
    with Session(database_engine) as database:
        saved = database.get(User, identity)
        if action == "purge":
            assert saved is None
            assert database.get(AccountErasure, identity) is not None
        else:
            assert saved is not None and saved.deletion_notice_sent_at is not None
            if action == "reminder":
                assert saved.deletion_reminder_sent_at is not None
    assert (
        process_account_deletions(
            database_engine, settings, mailbox, instant + timedelta(minutes=1)
        )
        == 0
    )
