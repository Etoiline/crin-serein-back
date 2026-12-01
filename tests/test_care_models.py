"""Vérifier les relations des soins sur une base SQLite éphémère avec références actives.

Les tests PostgreSQL complètent ces contrôles en partant du schéma réellement
migré. Ici, la suppression et les refus SQL ne reposent sur aucune route de soins.

L'activation des clés étrangères SQLite est indispensable pour observer les cascades et
restrictions déclarées. Ces tests isolent les invariants du stockage des validations de
formulaire et des protections HTTP.
"""

from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from sqlite3 import Connection
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import ConnectionPoolEntry

from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.db.base import Base
from crin_serein.horses.models import Horse


@pytest.fixture
def care_database() -> Iterator[Session]:
    """Activer les références uniquement sur la base neuve propre à cet essai."""
    engine = create_engine("sqlite+pysqlite://")

    @event.listens_for(engine, "connect")
    def enable_references(connection: Connection, _record: ConnectionPoolEntry) -> None:
        """SQLite désactive sinon les cascades et ne permettrait pas de les vérifier."""
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    try:
        with Session(engine) as database:
            yield database
    finally:
        engine.dispose()


def create_parents(database: Session) -> tuple[UUID, UUID, UUID]:
    """Préparer un compte, un cheval et un type sans données de travail."""
    now = now_utc()
    user = User(email="soins@example.com", created_at=now)
    database.add(user)
    database.commit()
    horse = Horse(owner_id=user.id, name="Serein", created_at=now, updated_at=now)
    care_type = CareType(code="cure", label="Cure")
    database.add_all([horse, care_type])
    database.commit()
    return user.id, horse.id, care_type.id


def care_values(horse_id: UUID, care_type_id: UUID) -> dict[str, Any]:
    """Fournir une date calendaire fixe et des horodatages cohérents."""
    now = now_utc()
    return {
        "horse_id": horse_id,
        "care_type_id": care_type_id,
        "care_date": date(2020, 1, 1),
        "created_at": now,
        "updated_at": now,
    }


def test_duplicate_day_and_horse_cascade_keep_other_data(care_database: Session) -> None:
    """Garder les soins d'un autre cheval, le compte et le type commun après DELETE."""
    owner_id, horse_id, type_id = create_parents(care_database)
    now = now_utc()
    other = Horse(owner_id=owner_id, name="Autre", created_at=now, updated_at=now)
    care_database.add(other)
    care_database.commit()
    care_database.add_all(
        [CareEvent(**care_values(horse_id, type_id)), CareEvent(**care_values(horse_id, type_id))]
    )
    kept = CareEvent(**care_values(other.id, type_id))
    care_database.add(kept)
    care_database.commit()
    assert len(care_database.scalars(select(CareEvent)).all()) == 3
    horse = care_database.get(Horse, horse_id)
    assert horse is not None
    care_database.delete(horse)
    care_database.commit()
    assert care_database.scalars(select(CareEvent.id)).all() == [kept.id]
    assert care_database.get(Horse, other.id) is not None
    assert care_database.get(User, owner_id) is not None
    assert care_database.get(CareType, type_id) is not None


@pytest.mark.parametrize(
    "invalid",
    [
        {"horse_id": uuid4()},
        {"care_type_id": uuid4()},
        {"end_date": date(2019, 12, 31)},
        {"professional": "x" * 101},
        {"product": " "},
        {"notes": "x" * 5001},
        {"notes": ""},
        {"price": Decimal("-0.01")},
        {"price": Decimal("100000000")},
    ],
)
def test_invalid_care_cannot_be_saved(care_database: Session, invalid: dict[str, Any]) -> None:
    """Refuser les références, bornes et dates incohérentes même hors de l'API."""
    _, horse_id, type_id = create_parents(care_database)
    care_database.add(CareEvent(**(care_values(horse_id, type_id) | invalid)))
    with pytest.raises(IntegrityError):
        care_database.commit()
    care_database.rollback()
    assert care_database.scalars(select(CareEvent)).all() == []


def test_used_catalog_entry_cannot_be_deleted(care_database: Session) -> None:
    """Empêcher de perdre la catégorie d'un soin, même avec une écriture SQL directe."""
    _, horse_id, type_id = create_parents(care_database)
    care_database.add(CareEvent(**care_values(horse_id, type_id)))
    care_database.commit()
    care_type = care_database.get(CareType, type_id)
    assert care_type is not None
    care_database.delete(care_type)
    with pytest.raises(IntegrityError):
        care_database.commit()
    care_database.rollback()
    assert care_database.get(CareType, type_id) is not None
    assert len(care_database.scalars(select(CareEvent)).all()) == 1


def test_cure_accepts_optional_or_future_end(care_database: Session) -> None:
    """Conserver une fin non renseignée ou prévue au-delà du jour courant."""
    _, horse_id, type_id = create_parents(care_database)
    future = now_utc().date() + timedelta(days=10)
    care_database.add_all(
        [
            CareEvent(**care_values(horse_id, type_id)),
            CareEvent(**care_values(horse_id, type_id), end_date=future),
        ]
    )
    care_database.commit()
    assert set(care_database.scalars(select(CareEvent.end_date))) == {None, future}
