"""Vérifier que deux transactions PostgreSQL ne consomment pas la même capacité démo.

Les données et le verrou appartiennent à la pile CI jetable. Les scénarios gardent
une première écriture ouverte pour vérifier l'attente et le recomptage du second
worker, avec le rôle SQL limité réellement utilisé par l'API.

La seconde transaction doit attendre puis recompter après la première écriture
confirmée. Les plafonds portent sur le résultat partagé en base, et non sur deux
lectures initiales qui verraient simultanément la même place disponible.
"""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Literal
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.demo.limits import (
    ensure_demo_capacity,
    ensure_demo_photo_capacity,
    lock_demo_data,
)
from crin_serein.demo.models import DemoState
from crin_serein.horses.models import Horse

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1", reason="Lancer verify_ci.py"
    ),
]


@pytest.fixture
def demo_storage_case() -> Iterator[tuple[Engine, Settings, UUID, list[UUID]]]:
    """Préparer deux fiches fictives et conserver les lignes étrangères au scénario."""
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
        demo_mode=True,
        email_mode="disabled",
        account_jobs_enabled=False,
        demo_max_horses=3,
        demo_max_photo_bytes=8,
    )
    engine = create_database_engine(settings)
    user_id, horse_ids = uuid4(), [uuid4(), uuid4()]
    created_state = False
    try:
        with Session(engine) as database, database.begin():
            now = now_utc()
            created_state = (
                database.execute(
                    insert(DemoState)
                    .values(id=1, reset_at=now)
                    .on_conflict_do_nothing(index_elements=[DemoState.id])
                    .returning(DemoState.id)
                ).scalar_one_or_none()
                is not None
            )
            database.add(
                User(id=user_id, email=f"demo-capacity-{user_id.hex}@example.com", created_at=now)
            )
            database.flush()
            for horse_id in horse_ids:
                database.add(
                    Horse(
                        id=horse_id,
                        owner_id=user_id,
                        name="Fiche fictive",
                        created_at=now,
                        updated_at=now,
                    )
                )
        yield engine, settings, user_id, horse_ids
    finally:
        with Session(engine) as database, database.begin():
            database.execute(delete(Horse).where(Horse.owner_id == user_id))
            database.execute(delete(User).where(User.id == user_id))
            if created_state:
                database.execute(delete(DemoState).where(DemoState.id == 1))
        engine.dispose()


@pytest.mark.parametrize("resource", ["horses", "photos"])
def test_concurrent_demo_writes_recheck_capacity_after_lock(
    demo_storage_case: tuple[Engine, Settings, UUID, list[UUID]],
    resource: Literal["horses", "photos"],
) -> None:
    """La première écriture gagne ; la seconde attend puis refuse sans dépasser le budget."""
    engine, settings, user_id, horse_ids = demo_storage_case
    reserved, attempted, release = Event(), Event(), Event()

    def write(index: int) -> int:
        """Reproduire la transaction de stockage, avec un arrêt avant le premier commit."""
        try:
            with Session(engine) as database, database.begin():
                if index == 1:
                    attempted.set()
                lock_demo_data(database)
                if resource == "horses":
                    ensure_demo_capacity(database, settings, user_id, "horses")
                    now = now_utc()
                    database.add(
                        Horse(
                            owner_id=user_id,
                            name="Ajout concurrent",
                            created_at=now,
                            updated_at=now,
                        )
                    )
                else:
                    pixels = b"pixels"
                    ensure_demo_photo_capacity(
                        database, settings, user_id, pixels, horse_ids[index]
                    )
                    horse = database.get(Horse, horse_ids[index])
                    assert horse is not None
                    horse.photo_data, horse.photo_version = pixels, uuid4()
                if index == 0:
                    reserved.set()
                    assert release.wait(timeout=15)
            return 201
        except HTTPException as error:
            return error.status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(write, 0)
        assert reserved.wait(timeout=15)
        second = workers.submit(write, 1)
        try:
            assert attempted.wait(timeout=15)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.2)
        finally:
            release.set()
        assert first.result(timeout=15) == 201
        assert second.result(timeout=15) == 409
    with Session(engine) as database:
        assert database.scalar(select(func.count(Horse.id)).where(Horse.owner_id == user_id)) == (
            3 if resource == "horses" else 2
        )
        assert (
            database.scalar(
                select(func.sum(func.length(Horse.photo_data))).where(Horse.owner_id == user_id)
            )
            or 0
        ) == (0 if resource == "horses" else 6)
