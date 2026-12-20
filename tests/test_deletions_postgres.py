"""Exercer les suppressions concurrentes avec deux sessions HTTP et PostgreSQL.

Les tests coordonnent les écritures au niveau du pilote SQL. Ils couvrent une
modification avant le DELETE, deux suppressions simultanées et les deux ordres
possibles entre un ajout et la suppression du cheval qui va le recevoir.
"""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from threading import Barrier, Event
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import Cursor
from sqlalchemy import Engine, delete, event, select, text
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


def wait_for_blocked_request(engine: Engine, holder: int) -> None:
    """Attendre une contention réelle sur la première transaction avant de la libérer.

    Une connexion d'observation lit un état neuf à chaque passage. Le délai
    limite seulement l'attente en cas de régression. L'ordre des deux écritures
    est établi par PostgreSQL, indépendamment de la vitesse des clients HTTP.
    """
    waiting = text(
        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
        "WHERE datname = current_database() AND usename = current_user "
        "AND :holder = ANY(pg_blocking_pids(pid)))"
    )
    deadline = monotonic() + 10
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
        while monotonic() < deadline:
            if observer.scalar(waiting, {"holder": holder}):
                return
            sleep(0.02)
    pytest.fail("La seconde écriture n'a jamais attendu la première sur le cheval.")


@pytest.mark.parametrize("kind", ["care", "punctual", "automatic", "general"])
@pytest.mark.parametrize("delete_first", [True, False], ids=["delete-first", "add-first"])
def test_addition_during_horse_deletion(
    deletion_clients: tuple[Engine, TestClient, TestClient], kind: str, delete_first: bool
) -> None:
    """Éviter une référence disparue et préserver tout ajout soumis à la cascade."""
    engine, first, second = deletion_clients
    horse = post(first, "/horses", {"name": "Serein"}).json()
    path = f"/horses/{horse['id']}"
    type_id = next(
        item["id"] for item in first.get("/care-types").json() if item["code"] == "vaccin"
    )
    payload: dict[str, Any] = {"care_type_id": type_id}
    if kind == "care":
        collection, table = f"{path}/care-events", "care_events"
        payload["care_date"] = "2024-01-01"
    elif kind == "general":
        collection, table = "/care-reminders/automatic", "general_care_reminders"
        payload.update(frequency_interval=1, frequency_unit="years")
    else:
        collection, table = f"{path}/care-reminders", "care_reminders"
        if kind == "automatic":
            payload.update(automatic=True, frequency_interval=1, frequency_unit="years")
        else:
            payload["due_date"] = "2028-01-01"

    # Arrêter le DELETE après son exécution mais avant le commit. Dans l'autre
    # sens, arrêter l'ajout AVANT l'INSERT, pour vérifier que la protection
    # existe déjà sans dépendre du verrou implicite de la clé étrangère.
    hook = "after_cursor_execute" if delete_first else "before_cursor_execute"
    statement = "DELETE FROM horses " if delete_first else f"INSERT INTO {table} "
    holder: Queue[int] = Queue()
    resume = Event()

    def pause(_connection: object, cursor: Cursor[Any], sql: str, *_args: object) -> None:
        if sql.startswith(statement):
            holder.put(cursor.connection.info.backend_pid)
            assert resume.wait(timeout=20)

    event.listen(engine, hook, pause)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            try:
                if delete_first:
                    deletion = workers.submit(delete_revision, first, path, horse["revision"])
                    pid = holder.get(timeout=10)
                    addition = workers.submit(post, second, collection, payload)
                else:
                    addition = workers.submit(post, second, collection, payload)
                    pid = holder.get(timeout=10)
                    deletion = workers.submit(delete_revision, first, path, horse["revision"])
                wait_for_blocked_request(engine, pid)
            finally:
                resume.set()
            removed = deletion.result(timeout=15)
            created = addition.result(timeout=15)
    finally:
        event.remove(engine, hook, pause)

    if delete_first:
        assert removed.status_code == 204
        assert "Location" not in created.headers
        if kind == "general":
            assert created.status_code == 422 and created.json()["error"]["fields"] == ["horse_id"]
            assert first.get("/care-reminders/general").json() == []
        else:
            assert (
                created.status_code == 404 and created.json()["error"]["code"] == "horse_not_found"
            )
        assert first.get("/care-events").json()["total"] == 0
        assert first.get("/care-reminders").json()["items"] == []
    elif kind == "general":
        # La règle du compte reste valide pour les futurs chevaux. La réponse
        # est celle de sa création, quand le cheval était encore présent.
        assert created.status_code == 200 and removed.status_code == 204
        assert created.json()["reminders"][0]["horse_id"] == horse["id"]
        assert first.get("/care-reminders/general").json() == [created.json()["rule"]]
        assert first.get("/care-reminders").json()["items"] == []
    else:
        assert created.status_code == 201
        assert (
            removed.status_code == 409
            and removed.json()["error"]["code"] == "horse_revision_conflict"
        )
        assert first.get(created.headers["Location"]).json() == created.json()
        current = first.get(path).json()
        assert current["revision"] != horse["revision"]
        assert delete_revision(first, path, current["revision"]).status_code == 204
        assert first.get(created.headers["Location"]).status_code == 404
