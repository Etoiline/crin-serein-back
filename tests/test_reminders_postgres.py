"""Contrôler la migration et les contraintes des rappels avec PostgreSQL réel.

Seules des lignes fictives rattachées à un compte UUID propre au test sont créées
et retirées ; les données existantes et le catalogue migré restent conservés.

Les contrôles portent sur les contraintes de fréquence, d'unicité et de références
appliquées par PostgreSQL. Ils complètent les aperçus et refus HTTP sans supposer que
les validations Pydantic suffisent à protéger le stockage.
"""

import os
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.horses.models import Horse
from crin_serein.main import create_app
from crin_serein.reminders.listing import reminder_calendar, reminder_page
from crin_serein.reminders.models import CareReminder
from tests.auth_support import Mailbox, csrf_headers, login, post, register_verified
from tests.test_reminder_pagination import assert_sql_calendar_arithmetic, populate_reminder_pages

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1",
        reason="Lancer database-tests pour PostgreSQL",
    ),
]


@pytest.fixture
def reminder_pg_engine() -> Iterator[Engine]:
    """Employer le rôle API limité avec les secrets montés uniquement dans la pile de tests."""
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    try:
        yield engine
    finally:
        engine.dispose()


def test_reminder_pages_and_calendar_postgres(reminder_pg_engine: Engine) -> None:
    """Vérifier les fenêtres SQL, les héritages et les dates natives avec le rôle limité."""
    assert_sql_calendar_arithmetic(reminder_pg_engine)
    owner_id, now = uuid4(), now_utc()
    with Session(reminder_pg_engine) as database:
        database.add(
            User(
                id=owner_id,
                email=f"reminder-pages-{owner_id}@example.com",
                password_hash="test-only",
                email_verified_at=now,
                created_at=now,
            )
        )
        database.commit()
        try:
            horse = Horse(owner_id=owner_id, name="Serein", created_at=now, updated_at=now)
            database.add(horse)
            database.flush()
            types = {item.code: item.id for item in database.scalars(select(CareType))}
            populate_reminder_pages(database, horse, types)
            first = reminder_page(database, owner_id, None, None, 0, 25)
            second = reminder_page(database, owner_id, None, None, 25, 25)
            assert first.total == second.total == 84
            assert len(first.items) == len(second.items) == 25
            assert not ({item.id for item in first.items} & {item.id for item in second.items})
            month = reminder_calendar(database, owner_id, None, None, "2024-02")
            assert month.undated_total == 30 and len(month.days) == 1
            assert month.days[0].total == 31 and len(month.days[0].items) == 2
            day = reminder_page(database, owner_id, None, None, 25, 25, date(2024, 2, 29))
            assert day.total == 31 and len(day.items) == 6
        finally:
            database.execute(delete(Horse).where(Horse.owner_id == owner_id))
            database.execute(delete(User).where(User.id == owner_id))
            database.commit()


def test_reminder_persistence_constraints_and_cascade(reminder_pg_engine: Engine) -> None:
    """Vérifier les deux champs facultatifs, les références et la suppression par cheval."""
    label = uuid4().hex
    owner_id = uuid4()
    now = now_utc()
    with Session(reminder_pg_engine) as database:
        owner = User(
            id=owner_id,
            email=f"reminder-{label}@example.com",
            display_name="Test",
            password_hash="test-only-placeholder",
            email_verified_at=now,
            created_at=now,
        )
        database.add(owner)
        database.commit()
        try:
            care_type = database.scalar(select(CareType).where(CareType.code == "marechal"))
            assert care_type is not None
            horse = Horse(owner_id=owner_id, name="Serein", created_at=now, updated_at=now)
            kept_horse = Horse(owner_id=owner_id, name="Aurore", created_at=now, updated_at=now)
            database.add_all([horse, kept_horse])
            database.commit()
            horse_id, type_id = horse.id, care_type.id
            values: dict[str, Any] = {
                "horse_id": horse_id,
                "care_type_id": type_id,
                "due_date": date(2099, 12, 31),
                "created_at": now,
                "updated_at": now,
            }
            first = CareReminder(**values)
            repeated = CareReminder(**values, frequency_interval=6, frequency_unit="weeks")
            kept = CareReminder(**(values | {"horse_id": kept_horse.id}))
            database.add_all([first, repeated, kept])
            database.commit()
            kept_id = kept.id
            assert first.frequency_interval is None and first.frequency_unit is None
            assert repeated.frequency_interval == 6 and repeated.frequency_unit == "weeks"
            automatic = CareReminder(
                **(values | {"due_date": None}),
                automatic=True,
                frequency_interval=1,
                frequency_unit="years",
            )
            database.add(automatic)
            database.commit()
            assert automatic.automatic and automatic.due_date is None
            invalid_values: list[dict[str, Any]] = [
                {"frequency_interval": 0, "frequency_unit": "days"},
                {"frequency_interval": 1000, "frequency_unit": "months"},
                {"frequency_interval": 1},
                {"frequency_unit": "weeks"},
                {"frequency_interval": 6, "frequency_unit": "year"},
                {"horse_id": uuid4()},
                {"care_type_id": uuid4()},
                {"updated_at": now - timedelta(seconds=1)},
                {"due_date": None},
                {"automatic": True},
                {"automatic": True, "frequency_interval": 1, "frequency_unit": "years"},
                {
                    "automatic": True,
                    "due_date": None,
                    "frequency_interval": 1,
                    "frequency_unit": "years",
                },
            ]
            for invalid in invalid_values:
                database.add(CareReminder(**(values | invalid)))
                with pytest.raises(IntegrityError):
                    database.commit()
                database.rollback()
            with pytest.raises(IntegrityError):
                database.execute(delete(CareType).where(CareType.id == type_id))
                database.commit()
            database.rollback()
            database.execute(delete(Horse).where(Horse.id == horse_id))
            database.commit()
            remaining = database.scalars(
                select(CareReminder).join(Horse).where(Horse.owner_id == owner_id)
            ).all()
            assert [item.id for item in remaining] == [kept_id]
            assert database.get(CareType, type_id) is not None
        finally:
            database.rollback()
            database.execute(delete(Horse).where(Horse.owner_id == owner_id))
            database.execute(delete(User).where(User.id == owner_id))
            database.commit()


def test_automatic_reminder_http_with_postgres(reminder_pg_engine: Engine) -> None:
    """Exercer le calcul groupé et les écritures HTTP avec le rôle API limité réel."""
    label = uuid4().hex
    email = f"automatic-{label}@example.com"
    settings = Settings(_env_file=None)
    mailbox = Mailbox()
    with TestClient(
        create_app(settings, reminder_pg_engine, mailbox),
        client=(label, 50000),
        headers={"Origin": settings.public_web_url},
    ) as client:
        try:
            register_verified(client, mailbox, email)
            assert login(client, email).status_code == 200
            horse_id = post(client, "/horses", {"name": "Serein"}).json()["id"]
            types = client.get("/care-types").json()
            vaccine = next(item["id"] for item in types if item["code"] == "vaccin")
            care = post(
                client,
                f"/horses/{horse_id}/care-events",
                {"care_type_id": vaccine, "care_date": "2024-02-29"},
            )
            assert care.status_code == 201
            path = f"/horses/{horse_id}/care-reminders"
            payload = {
                "care_type_id": vaccine,
                "automatic": True,
                "frequency_interval": 1,
                "frequency_unit": "years",
            }
            response = post(client, path, payload)
            assert response.status_code == 201 and response.json()["due_date"] == "2025-02-28"
            assert client.get(
                "/care-reminders", params={"horse_id": horse_id, "care_type_id": vaccine}
            ).json()["items"] == [response.json()]
            assert post(client, path, payload).status_code == 409
            updated = client.put(
                response.headers["Location"],
                json={**payload, "frequency_interval": 6, "frequency_unit": "months"},
                headers=csrf_headers(client),
            )
            assert updated.status_code == 200 and updated.json()["due_date"] == "2024-08-29"
            second_horse = post(client, "/horses", {"name": "Aurore"}).json()["id"]
            settings_all = {
                "care_type_id": vaccine,
                "frequency_interval": 1,
                "frequency_unit": "years",
            }
            previews = client.get("/care-reminders/preview", params=settings_all).json()
            assert {item["horse_id"] for item in previews} == {horse_id, second_horse}
            bulk = post(client, "/care-reminders/automatic", settings_all)
            assert bulk.status_code == 200 and len(bulk.json()["reminders"]) == 2
            assert response.json()["id"] in {item["id"] for item in bulk.json()["reminders"]}
            assert (
                next(item for item in bulk.json()["reminders"] if item["horse_id"] == horse_id)[
                    "due_date"
                ]
                == "2024-08-29"
            )
            duplicate = post(
                client, "/care-reminders/automatic", {**settings_all, "frequency_interval": 2}
            )
            assert duplicate.status_code == 409
            assert duplicate.json()["error"]["code"] == "general_reminder_already_configured"
            assert client.get("/care-reminders/general").json() == [bulk.json()["rule"]]
            changed = client.put(
                f"/care-reminders/general/{bulk.json()['rule']['id']}",
                json={**settings_all, "frequency_interval": 2},
                headers=csrf_headers(client),
            )
            assert changed.status_code == 200
            assert changed.json()["rule"]["frequency_interval"] == 2
            assert (
                next(item for item in changed.json()["reminders"] if item["horse_id"] == horse_id)[
                    "frequency_interval"
                ]
                == 6
            )
            second_reminder = next(
                item for item in bulk.json()["reminders"] if item["horse_id"] == second_horse
            )
            assert second_reminder["due_date"] is None
            assert (
                client.delete(
                    f"/care-reminders/general/{bulk.json()['rule']['id']}",
                    headers={**csrf_headers(client), "Content-Type": "application/json"},
                ).status_code
                == 204
            )
            assert (
                client.delete(
                    response.headers["Location"],
                    headers={**csrf_headers(client), "Content-Type": "application/json"},
                ).status_code
                == 204
            )
            assert client.get("/care-reminders").json()["items"] == []
            with Session(reminder_pg_engine) as database:
                assert database.get(CareEvent, UUID(care.json()["id"])) is not None
        finally:
            with Session(reminder_pg_engine) as database:
                owner = database.scalar(select(User).where(User.email == email))
                if owner is not None:
                    database.execute(delete(Horse).where(Horse.owner_id == owner.id))
                    database.delete(owner)
                    database.commit()
