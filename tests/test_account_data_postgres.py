"""Vérifier instantané d'export et coordination des traitements sur PostgreSQL jetable."""

import io
import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import UUID, uuid4
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from crin_serein.auth import data_export
from crin_serein.auth.deletion import erase_account, process_account_deletions
from crin_serein.auth.email_templates import EmailContent
from crin_serein.auth.models import AccountErasure, User
from crin_serein.auth.security import now_utc, password_hasher
from crin_serein.care.models import CareEvent, CareType
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.horses.models import Horse
from crin_serein.main import create_app
from tests.auth_support import PASSWORD, Mailbox, csrf_headers, login

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1", reason="Lancer verify_ci.py"
    ),
]


@pytest.fixture
def account_case() -> Iterator[tuple[Engine, Settings, UUID, UUID, str]]:
    """Isoler le compte et son carnet avec les droits limités de l'API réelle."""
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    user_id, horse_id = uuid4(), uuid4()
    email = f"account-data-{user_id.hex}@example.com"
    now = now_utc()
    try:
        with Session(engine) as database:
            care_type = database.scalar(select(CareType).where(CareType.code == "vaccin"))
            assert care_type is not None
            database.add(
                User(
                    id=user_id,
                    email=email,
                    password_hash=password_hasher.hash(PASSWORD),
                    is_active=True,
                    email_verified_at=now,
                    created_at=now,
                )
            )
            database.flush()
            database.add(
                Horse(id=horse_id, owner_id=user_id, name="Avant", created_at=now, updated_at=now)
            )
            database.flush()
            database.add(
                CareEvent(
                    horse_id=horse_id,
                    care_type_id=care_type.id,
                    care_date=now.date(),
                    price=Decimal("0.10"),
                    created_at=now,
                    updated_at=now,
                )
            )
            database.commit()
        yield engine, settings, user_id, horse_id, email
    finally:
        with Session(engine) as database:
            erase_account(database, user_id)
            database.execute(delete(AccountErasure).where(AccountErasure.user_id == user_id))
            database.commit()
        engine.dispose()


def test_export_uses_one_postgres_snapshot(
    account_case: tuple[Engine, Settings, UUID, UUID, str],
) -> None:
    """Une modification concurrente de fiche et prix ne produit jamais un export hybride."""
    engine, settings, _user_id, horse_id, email = account_case
    horses_read, continue_export = Event(), Event()
    original_records = data_export.records

    def paused_records(
        values: Iterator[object], fields: tuple[str, ...]
    ) -> list[dict[str, object]]:
        """Suspendre après lecture des chevaux et avant celle de leurs soins."""
        rows = original_records(values, fields)
        if fields is data_export.HORSE_FIELDS:
            horses_read.set()
            assert continue_export.wait(timeout=15)
        return rows

    with TestClient(
        create_app(settings, engine, Mailbox()),
        client=(uuid4().hex, 50000),
        headers={"Origin": settings.public_web_url},
    ) as client:
        assert login(client, email).status_code == 200
        headers = csrf_headers(client)
        with (
            patch("crin_serein.auth.data_export.records", paused_records),
            ThreadPoolExecutor(max_workers=1) as workers,
        ):
            pending = workers.submit(
                client.post,
                "/auth/data-export",
                json={"current_password": PASSWORD},
                headers=headers,
            )
            try:
                assert horses_read.wait(timeout=15)
                with Session(engine) as database:
                    horse = database.get(Horse, horse_id)
                    care = database.scalar(select(CareEvent).where(CareEvent.horse_id == horse_id))
                    assert horse is not None and care is not None
                    horse.name, care.price = "Après", Decimal("90.00")
                    database.commit()
            finally:
                continue_export.set()
            response = pending.result(timeout=15)
        assert response.status_code == 200, response.text
        with ZipFile(io.BytesIO(response.content)) as archive:
            data = json.loads(archive.read("donnees.json"))
            assert data["chevaux"][0]["name"] == "Avant"
            assert data["soins"][0]["price"] == "0.10"


def test_workers_do_not_duplicate_a_reminder_and_purge_references(
    account_case: tuple[Engine, Settings, UUID, UUID, str],
) -> None:
    """Le second worker saute la ligne verrouillée, puis la purge retire le seul carnet visé."""
    engine, settings, user_id, horse_id, _email = account_case
    now = now_utc()
    with Session(engine) as database:
        user = database.get(User, user_id)
        assert user is not None
        user.is_active = False
        user.deletion_requested_at = now - timedelta(days=6)
        user.deletion_scheduled_at = now + timedelta(days=1)
        user.deletion_notice_sent_at = now - timedelta(days=6)
        database.commit()
    sending, release = Event(), Event()

    class PausedMailbox(Mailbox):
        """Garder la transaction ouverte le temps de faire passer un second worker."""

        def send(self, recipient: str, content: EmailContent) -> None:
            sending.set()
            assert release.wait(timeout=15)
            super().send(recipient, content)

    mailbox = PausedMailbox()
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(process_account_deletions, engine, settings, mailbox, now)
        try:
            assert sending.wait(timeout=15)
            assert process_account_deletions(engine, settings, mailbox, now) == 0
        finally:
            release.set()
        assert pending.result(timeout=15) == 1
    assert len(mailbox.messages) == 1
    process_account_deletions(engine, settings, mailbox, now + timedelta(days=2))
    with Session(engine) as database:
        assert database.get(User, user_id) is None
        assert database.get(Horse, horse_id) is None
        assert database.scalar(select(CareEvent).where(CareEvent.horse_id == horse_id)) is None
        assert database.get(AccountErasure, user_id) is not None
