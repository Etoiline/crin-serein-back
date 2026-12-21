"""Exercer les pages SQL, les résumés mensuels et les dates calculées des rappels.

Les additions de mois et d'années sont rapprochées des pages et compteurs réellement
obtenus. Le résumé mensuel doit lire les aperçus et les compteurs en une seule
instruction, même sans journée à afficher, et exclure les données d'un autre compte.
"""

from datetime import date
from uuid import UUID, uuid5

from fastapi.testclient import TestClient
from sqlalchemy import Date, Engine, literal, select
from sqlalchemy.orm import Session

from crin_serein.auth.security import now_utc
from crin_serein.care.models import CareEvent
from crin_serein.core.config import Settings
from crin_serein.horses.models import Horse
from crin_serein.reminders.listing import NextReminderDate
from crin_serein.reminders.models import CareReminder, GeneralCareReminder
from crin_serein.reminders.schemas import FrequencyUnit
from crin_serein.reminders.services import next_care_date
from tests.auth_support import Mailbox, login, register_verified
from tests.test_private_read_queries import sql_operations
from tests.test_reminders import reminder_client as reminder_client
from tests.test_reminders import reminder_horse as reminder_horse
from tests.test_reminders import reminder_types as reminder_types


def assert_sql_calendar_arithmetic(engine: Engine) -> None:
    """Comparer les dialectes réels à l'aperçu Python sur les bornes du calendrier."""
    intervals: list[tuple[int, FrequencyUnit]] = [
        (1, "days"),
        (2, "days"),
        (4, "weeks"),
        (1, "months"),
        (12, "months"),
        (1, "years"),
        (999, "years"),
    ]
    with Session(engine) as database:
        for last in (
            date(1, 1, 31),
            date(4, 2, 29),
            date(2024, 1, 31),
            date(2024, 2, 29),
            date(2099, 1, 31),
            date(9998, 12, 31),
            date(9999, 11, 30),
            date(9999, 12, 30),
        ):
            for interval, unit in intervals:
                try:
                    expected = next_care_date(last, interval, unit)
                except OverflowError:
                    expected = None
                actual = database.scalar(
                    select(
                        NextReminderDate(literal(last, Date()), literal(interval), literal(unit))
                    )
                )
                assert actual == expected, (last, interval, unit, actual, expected)
        assert (
            database.scalar(
                select(NextReminderDate(literal(None, Date()), literal(1), literal("months")))
            )
            is None
        )


def populate_reminder_pages(database: Session, horse: Horse, types: dict[str, UUID]) -> UUID:
    """Créer 84 échéances : 54 datées et 30 héritages en attente, sans données partagées."""
    now = now_utc()
    database.add_all(
        [
            Horse(owner_id=horse.owner_id, name=f"Autre {index}", created_at=now, updated_at=now)
            for index in range(29)
        ]
    )
    general = GeneralCareReminder(
        owner_id=horse.owner_id,
        care_type_id=types["vaccin"],
        frequency_interval=1,
        frequency_unit="years",
        created_at=now,
        updated_at=now,
    )
    database.add(general)
    database.add(
        CareEvent(
            horse_id=horse.id,
            care_type_id=types["marechal"],
            care_date=date(2024, 1, 31),
            created_at=now,
            updated_at=now,
        )
    )
    database.add(
        CareReminder(
            horse_id=horse.id,
            care_type_id=types["marechal"],
            automatic=True,
            due_date=None,
            frequency_interval=1,
            frequency_unit="months",
            created_at=now,
            updated_at=now,
        )
    )
    database.add_all(
        [
            CareReminder(
                horse_id=horse.id,
                care_type_id=types["marechal"],
                automatic=False,
                due_date=date(2024, 2, 29) if index < 30 else date(2024, 3, 1),
                created_at=now,
                updated_at=now,
            )
            for index in range(53)
        ]
    )
    database.commit()
    return general.id


def test_sqlite_calendar_arithmetic(database_engine: Engine) -> None:
    """Garder le SQL SQLite et les aperçus cohérents avant les essais PostgreSQL."""
    assert_sql_calendar_arithmetic(database_engine)


def test_pages_and_calendar_keep_complete_counts(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    database_engine: Engine,
) -> None:
    """Parcourir les pages, le jour et les sans-date sans tronquer les compteurs du mois."""
    with Session(database_engine) as database:
        horse = database.get(Horse, UUID(reminder_horse))
        assert horse is not None
        rule_id = populate_reminder_pages(
            database, horse, {code: UUID(value) for code, value in reminder_types.items()}
        )
    pages = [
        reminder_client.get("/care-reminders", params={"offset": offset}).json()
        for offset in (0, 25, 50, 75)
    ]
    assert [len(page["items"]) for page in pages] == [25, 25, 25, 9]
    assert all(page["total"] == 84 and page["limit"] == 25 for page in pages)
    records = [item for page in pages for item in page["items"]]
    assert len({item["id"] for item in records}) == 84
    assert all(item["due_date"] is not None for item in records[:54])
    assert all(item["due_date"] is None for item in records[54:])
    assert reminder_client.get("/care-reminders", params={"offset": 1000}).json() == {
        "items": [],
        "total": 84,
        "offset": 1000,
        "limit": 25,
    }
    filtered = reminder_client.get(
        "/care-reminders",
        params={"horse_id": reminder_horse, "care_type_id": reminder_types["vaccin"]},
    ).json()
    assert filtered["total"] == 1 and filtered["items"][0]["id"] == str(
        uuid5(rule_id, reminder_horse)
    )
    day = reminder_client.get(
        "/care-reminders", params={"due_date": "2024-02-29", "offset": 25}
    ).json()
    assert day["total"] == 31 and len(day["items"]) == 6
    assert all(item["due_date"] == "2024-02-29" for item in day["items"])
    undated = reminder_client.get(
        "/care-reminders", params={"undated": "true", "offset": 25}
    ).json()
    assert undated["total"] == 30 and len(undated["items"]) == 5
    assert all(item["due_date"] is None for item in undated["items"])
    # Compter uniquement le GET du mois. La session, son activité et les CGU
    # restent contrôlées avant l'unique lecture des échéances du responsable.
    with sql_operations(database_engine) as operations:
        response = reminder_client.get("/care-reminders/calendar", params={"month": "2024-02"})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert operations.count("UPDATE") == 1
    assert len(operations) <= 4, operations
    calendar = response.json()
    assert calendar["month"] == "2024-02" and calendar["undated_total"] == 30
    assert len(calendar["days"]) == 1 and calendar["days"][0]["total"] == 31
    assert calendar["days"][0]["day"] == "2024-02-29"
    # Les dates et créations identiques doivent être départagées comme dans la liste.
    assert calendar["days"][0]["items"] == records[:2]
    assert (
        reminder_client.get("/care-reminders/calendar", params={"month": "2024-03"}).json()["days"][
            0
        ]["total"]
        == 23
    )
    # Le compteur des règles en attente ne dépend jamais du mois consulté.
    # Même aux deux bornes, aucune fausse journée ne doit porter ce total.
    for month in ("0001-01", "9999-12"):
        with sql_operations(database_engine) as operations:
            empty = reminder_client.get("/care-reminders/calendar", params={"month": month})
        assert empty.json() == {"month": month, "days": [], "undated_total": 30}
        assert len(operations) <= 4, operations

    # Les mêmes filtres doivent restreindre les deux parties de la réponse.
    params = {"month": "2024-02", "horse_id": reminder_horse}
    waiting = reminder_client.get(
        "/care-reminders/calendar", params={**params, "care_type_id": reminder_types["vaccin"]}
    )
    assert waiting.json() == {"month": "2024-02", "days": [], "undated_total": 1}
    dated = reminder_client.get(
        "/care-reminders/calendar", params={**params, "care_type_id": reminder_types["marechal"]}
    )
    assert dated.json() == {**calendar, "undated_total": 0}


def test_calendar_limits_previews_per_day_through_the_last_month(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    database_engine: Engine,
) -> None:
    """Conserver les 93 échéances dans les compteurs et ne rendre que 62 aperçus."""
    now = now_utc()
    with Session(database_engine) as database:
        # Trois créations simultanées par date, insérées en ordre décroissant.
        # Le classement doit repartir de un chaque jour, jusqu'au 31 décembre 9999.
        database.add_all(
            CareReminder(
                horse_id=UUID(reminder_horse),
                care_type_id=UUID(reminder_types["marechal"]),
                due_date=date(9999, 12, day),
                created_at=now,
                updated_at=now,
            )
            for day in range(31, 0, -1)
            for _ in range(3)
        )
        database.commit()

    with sql_operations(database_engine) as operations:
        result = reminder_client.get("/care-reminders/calendar", params={"month": "9999-12"})
    assert len(operations) <= 4, operations
    calendar = result.json()
    assert calendar["undated_total"] == 0
    records = reminder_client.get("/care-reminders", params={"limit": 100}).json()["items"]
    assert len(records) == 93
    assert calendar["days"] == [
        {"day": f"9999-12-{day:02d}", "total": 3, "items": records[start : start + 2]}
        for day, start in enumerate(range(0, 93, 3), start=1)
    ]


def test_reminder_page_and_calendar_validate_boundaries(reminder_client: TestClient) -> None:
    """Refuser les tailles excessives, mois impossibles et filtres de date contradictoires."""
    for field, value in (
        ("offset", "-1"),
        ("offset", "2147483648"),
        ("limit", "0"),
        ("limit", "101"),
        ("due_date", "2024-02-30"),
    ):
        response = reminder_client.get("/care-reminders", params={field: value})
        assert response.status_code == 422 and response.json()["error"]["fields"] == [field]
    assert (
        reminder_client.get(
            "/care-reminders", params={"due_date": "2024-02-29", "undated": "true"}
        ).status_code
        == 422
    )
    for month in ("0000-01", "2024-13", "2024-00", "2024-2", "invalide"):
        response = reminder_client.get("/care-reminders/calendar", params={"month": month})
        assert response.status_code == 422 and response.json()["error"]["fields"] == ["month"]


def test_calendar_and_page_exclude_other_accounts(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    database_engine: Engine,
    mailbox: Mailbox,
    settings: Settings,
) -> None:
    """Masquer aussi les compteurs et les aperçus d'un carnet étranger."""
    with Session(database_engine) as database:
        horse = database.get(Horse, UUID(reminder_horse))
        assert horse is not None
        populate_reminder_pages(
            database, horse, {code: UUID(value) for code, value in reminder_types.items()}
        )
    with TestClient(reminder_client.app, headers={"Origin": settings.public_web_url}) as other:
        assert other.get("/care-reminders/calendar", params={"month": "2024-02"}).status_code == 401
        register_verified(other, mailbox, "autre@example.com")
        assert login(other, "autre@example.com").status_code == 200
        assert other.get("/care-reminders/calendar", params={"month": "2024-02"}).json() == {
            "month": "2024-02",
            "days": [],
            "undated_total": 0,
        }
        assert other.get("/care-reminders").json()["total"] == 0
        for path, params in (
            ("/care-reminders", {}),
            ("/care-reminders/calendar", {"month": "2024-02"}),
        ):
            assert other.get(path, params={**params, "horse_id": reminder_horse}).status_code == 404
