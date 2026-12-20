"""Exercer les suppressions concurrentes avec deux sessions HTTP et PostgreSQL.

Les points de synchronisation sont placés juste avant l'envoi du SQL au pilote.
Une comparaison en Python suivie d'un effacement par identifiant seul échouerait
donc au premier scénario, même si les tests séquentiels de révision passaient.
"""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, event, select
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.horses.models import Horse
from crin_serein.main import create_app
from tests.auth_support import (
    Mailbox,
    csrf_headers,
    delete_revision,
    login,
    post,
    register_verified,
)

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1",
        reason="Lancer database-tests pour PostgreSQL",
    ),
]


@pytest.fixture
def deletion_clients() -> Iterator[tuple[Engine, TestClient, TestClient]]:
    """Séparer les cookies et les connexions SQL tout en partageant le même compte."""
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    mailbox = Mailbox()
    app = create_app(settings, engine, mailbox)
    key = uuid4().hex
    email = f"deletion-{key}@example.com"
    headers = {"Origin": settings.public_web_url}
    try:
        with (
            TestClient(app, client=(f"{key}-a", 50000), headers=headers) as first,
            TestClient(app, client=(f"{key}-b", 50001), headers=headers) as second,
        ):
            register_verified(first, mailbox, email)
            assert login(first, email).status_code == 200
            assert login(second, email).status_code == 200
            yield engine, first, second
    finally:
        # Les cascades portent uniquement sur les données du responsable fictif de ce test.
        with Session(engine) as database, database.begin():
            owners = select(User.id).where(User.email == email)
            database.execute(delete(Horse).where(Horse.owner_id.in_(owners)))
            database.execute(delete(User).where(User.email == email))
        engine.dispose()


@pytest.mark.parametrize(
    "table", ["horses", "care_events", "care_reminders", "general_care_reminders"]
)
def test_concurrent_delete_respects_last_write(
    deletion_clients: tuple[Engine, TestClient, TestClient], table: str
) -> None:
    """Laisser gagner une modification, puis départager deux confirmations à jour."""
    engine, first, second = deletion_clients
    horse = post(first, "/horses", {"name": "Serein"}).json()
    path = f"/horses/{horse['id']}"
    general = table == "general_care_reminders"
    payload: dict[str, str | int]
    if table == "horses":
        initial = horse
        payload = {"name": "Serein du pré"}
    else:
        type_id = next(
            item["id"] for item in first.get("/care-types").json() if item["code"] == "vaccin"
        )
        if table == "care_events":
            payload = {"care_type_id": type_id, "care_date": "2024-01-01"}
            created = post(first, f"{path}/care-events", payload)
            payload["notes"] = "Précision à conserver"
        elif general:
            payload = {"care_type_id": type_id, "frequency_interval": 1, "frequency_unit": "years"}
            created = post(first, "/care-reminders/automatic", payload)
            payload["frequency_interval"] = 2
        else:
            payload = {"care_type_id": type_id, "due_date": "2028-01-01"}
            created = post(first, f"{path}/care-reminders", payload)
            payload["due_date"] = "2028-02-01"
        initial = created.json()["rule"] if general else created.json()
        path = (
            f"/care-reminders/general/{initial['id']}" if general else created.headers["Location"]
        )

    ready, resume = Event(), Event()
    together = Barrier(2)

    def coordinate(_connection: object, _cursor: object, sql: str, *_args: object) -> None:
        """Ne bloquer ni les jetons CSRF ni les écritures de session."""
        if not sql.startswith(f"DELETE FROM {table} "):
            return
        if resume.is_set():
            # Deuxième phase. Les deux confirmations visent exactement la même révision.
            together.wait(timeout=10)
        else:
            ready.set()
            assert resume.wait(timeout=10)

    event.listen(engine, "before_cursor_execute", coordinate)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            stale = workers.submit(delete_revision, first, path, initial["revision"])
            try:
                # L'autre onglet valide après les contrôles HTTP de la suppression.
                assert ready.wait(timeout=10)
                saved = second.put(
                    path,
                    json=payload | {"revision": initial["revision"]},
                    headers=csrf_headers(second),
                )
                assert saved.status_code == 200
            finally:
                resume.set()
            assert stale.result(timeout=15).status_code == 409
            current = saved.json()["rule"] if general else saved.json()
            if general:
                assert first.get("/care-reminders/general").json() == [current]
            else:
                assert first.get(path).json() == current

            attempts = [
                workers.submit(delete_revision, client, path, current["revision"])
                for client in (first, second)
            ]
            # Seule la transaction qui a réellement retiré la ligne annonce un succès.
            assert sorted(job.result(timeout=15).status_code for job in attempts) == [204, 404]
    finally:
        event.remove(engine, "before_cursor_execute", coordinate)
