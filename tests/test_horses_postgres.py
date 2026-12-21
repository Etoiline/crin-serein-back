"""Exercer le schéma migré et les chevaux sur PostgreSQL avec le rôle API limité.

Les données portent un UUID propre à l'essai et le transport email reste fictif.
Le nettoyage vise seulement ces comptes et leurs fiches, jamais les autres lignes.
La pile CI neuve vérifie également le retour et la remontée de la migration.

Le parcours utilise les contraintes et la cascade des tables migrées plutôt qu'un schéma
recréé depuis les modèles courants. Les vérifications de migration complètent ainsi les
contrats HTTP exécutés sur une base en mémoire.
"""

import os
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from crin_serein.api import horses as horse_api
from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.horses.models import Horse
from crin_serein.horses.schemas import HorseView
from crin_serein.horses.services import update_owned_horse
from crin_serein.main import create_app
from tests.auth_support import (
    Mailbox,
    delete_revision,
    login,
    post,
    register_verified,
)
from tests.test_horse_pagination import populate_horses
from tests.test_horse_photos import photo
from tests.test_horses import put
from tests.test_private_read_queries import sql_operations

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1",
        reason="Lancer database-tests pour PostgreSQL",
    ),
]


@pytest.fixture
def horse_pg_engine() -> Iterator[Engine]:
    """Utiliser le compte API et son certificat montés dans le service de tests."""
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


def test_postgres_horse_pagination_and_search(horse_pg_engine: Engine) -> None:
    """Exercer Unicode, filtres et découpage SQL avec le rôle réel et un compte isolé."""
    label = uuid4().hex
    email = f"horse-pages-{label}@example.com"
    settings = Settings(_env_file=None)
    mailbox = Mailbox()
    with TestClient(
        create_app(settings, horse_pg_engine, mailbox),
        client=(label, 50000),
        headers={"Origin": settings.public_web_url},
    ) as client:
        try:
            register_verified(client, mailbox, email)
            assert login(client, email).status_code == 200
            owner_id = UUID(client.get("/auth/me").json()["user"]["id"])
            with Session(horse_pg_engine) as database:
                identifiers = populate_horses(database, owner_id)
            pages = [
                client.get("/horses", params={"offset": offset}).json() for offset in (0, 25, 50)
            ]
            assert [len(page["items"]) for page in pages] == [25, 25, 5]
            assert [item["id"] for page in pages for item in page["items"]] == identifiers
            assert all(page["total"] == page["all_total"] == 55 for page in pages)
            for query in ("ECLAIR français CŒUR", "%", "_", "/"):
                filtered = client.get(
                    "/horses", params={"q": query, "sex": "gelding", "offset": 25}
                ).json()
                assert filtered["total"] == 30 and filtered["all_total"] == 55
                assert len(filtered["items"]) == 5
            assert client.get("/horses", params={"sex": "unknown"}).json()["total"] == 1
            options = client.get("/horses/options").json()
            assert [item["id"] for item in options] == identifiers
            assert all(set(item) == {"id", "name"} for item in options)
        finally:
            with Session(horse_pg_engine) as database:
                owners = select(User.id).where(User.email == email)
                database.execute(delete(Horse).where(Horse.owner_id.in_(owners)))
                database.execute(delete(User).where(User.email == email))
                database.commit()


def test_postgres_all_sexes_can_be_created_filtered_and_updated(horse_pg_engine: Engine) -> None:
    """Vérifier la vraie borne VARCHAR, ignorée par SQLite, avec les trois codes autorisés."""
    label = uuid4().hex
    email = f"horse-sex-{label}@example.com"
    settings = Settings(_env_file=None)
    mailbox = Mailbox()
    with TestClient(
        create_app(settings, horse_pg_engine, mailbox),
        client=(label, 50000),
        headers={"Origin": settings.public_web_url},
    ) as client:
        try:
            register_verified(client, mailbox, email)
            assert login(client, email).status_code == 200
            horses = []
            for sex in ("mare", "gelding", "stallion"):
                result = post(client, "/horses", {"name": f"Cheval {sex}", "sex": sex})
                assert result.status_code == 201
                horse = result.json()
                horses.append(horse)
                assert client.get(f"/horses/{horse['id']}").json()["sex"] == sex
                filtered = client.get("/horses", params={"sex": sex}).json()
                assert filtered["total"] == 1 and filtered["items"] == [horse]
            updated = put(client, horses[1], {"name": "Entier modifié", "sex": "stallion"})
            assert updated.status_code == 200 and updated.json()["sex"] == "stallion"
            assert client.get("/horses", params={"sex": "stallion"}).json()["total"] == 2
            assert client.get("/horses", params={"sex": "gelding"}).json()["total"] == 0
            with Session(horse_pg_engine) as database:
                saved = database.get(Horse, UUID(horses[1]["id"]))
                assert saved is not None and saved.sex == "stallion"
        finally:
            with Session(horse_pg_engine) as database:
                owners = select(User.id).where(User.email == email)
                database.execute(delete(Horse).where(Horse.owner_id.in_(owners)))
                database.execute(delete(User).where(User.email == email))
                database.commit()


def test_postgres_journey_isolation_and_constraints(horse_pg_engine: Engine) -> None:
    """Vérifier persistance, isolation et refus SQL indépendants de Pydantic."""
    label = uuid4().hex
    emails = [f"horses-{index}-{label}@example.com" for index in range(2)]
    settings = Settings(_env_file=None)
    mailbox = Mailbox()
    app = create_app(settings, horse_pg_engine, mailbox)
    with TestClient(
        app, client=(label, 50000), headers={"Origin": settings.public_web_url}
    ) as client:
        try:
            register_verified(client, mailbox, emails[0])
            assert login(client, emails[0]).status_code == 200
            owner_id = UUID(client.get("/auth/me").json()["user"]["id"])
            result = post(
                client,
                "/horses",
                {"name": "Serein", "birth_year": 2015, "photo": photo(size=(48, 32))},
            )
            assert result.status_code == 201
            horse = result.json()
            horse_id = horse["id"]
            assert client.get(f"/horses/{horse_id}").json()["birth_year"] == 2015
            # Mesurer le GET après la création pour couvrir la lecture du bytea
            # sur le schéma migré, avec les droits du rôle utilisé par l'API.
            with sql_operations(horse_pg_engine) as operations:
                image = client.get(horse["photo_url"])
            assert image.status_code == 200 and image.headers["content-type"] == "image/webp"
            assert len(operations) <= 4, operations
            updated = put(
                client,
                horse,
                {"name": "Serein du pré", "birth_date": "2015-04-12", "notes": "Note réelle"},
            )
            assert updated.status_code == 200
            assert client.get("/horses").json()["items"] == [updated.json()]
            with Session(horse_pg_engine) as database:
                saved = database.get(Horse, UUID(horse_id))
                assert saved is not None and saved.owner_id == owner_id and saved.birth_year is None
                assert (
                    database.execute(
                        text("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
                    ).scalar_one()
                    is True
                )
                for invalid in (
                    {"name": " "},
                    {"birth_date": "2015-04-12", "birth_year": 2015},
                    {"birth_year": 0},
                    {"sex": "invalid"},
                    {"breed": "x" * 101},
                    {"notes": "x" * 5001},
                    {"owner_id": uuid4()},
                ):
                    values: dict[str, object] = {
                        "owner_id": owner_id,
                        "name": "Serein",
                        "created_at": now_utc(),
                        "updated_at": now_utc(),
                        **invalid,
                    }
                    database.add(Horse(**values))
                    # Une borne VARCHAR est un refus de type PostgreSQL ; les
                    # autres cas exercent les contraintes CHECK ou de référence.
                    expected = DataError if "breed" in invalid else IntegrityError
                    with pytest.raises(expected):
                        database.commit()
                    database.rollback()
            assert post(client, "/auth/logout", {}).status_code == 204
            register_verified(client, mailbox, emails[1])
            assert login(client, emails[1]).status_code == 200
            assert client.get("/horses").json()["items"] == []
            assert client.get(f"/horses/{horse_id}").status_code == 404
            assert client.get(horse["photo_url"]).status_code == 404
            assert put(client, updated.json(), {"name": "Refusé"}).status_code == 404
            path = f"/horses/{horse_id}"
            assert delete_revision(client, path, updated.json()["revision"]).status_code == 404
            assert post(client, "/auth/logout", {}).status_code == 204
            assert login(client, emails[0]).status_code == 200
            assert client.get(f"/horses/{horse_id}").json() == updated.json()
            deleted = delete_revision(client, path, updated.json()["revision"])
            assert deleted.status_code == 204 and deleted.content == b""
            assert client.get("/horses").json()["items"] == []
            assert client.get(f"/horses/{horse_id}").status_code == 404
            with Session(horse_pg_engine) as database:
                assert database.get(Horse, UUID(horse_id)) is None
        finally:
            with Session(horse_pg_engine) as database:
                owners = select(User.id).where(User.email.in_(emails))
                database.execute(delete(Horse).where(Horse.owner_id.in_(owners)))
                database.execute(delete(User).where(User.email.in_(emails)))
                database.commit()


def test_postgres_concurrent_writes_accept_only_one_revision(
    horse_pg_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deux écritures parties de la même fiche ne peuvent pas réussir ensemble."""
    label = uuid4().hex
    email = f"horses-race-{label}@example.com"
    settings = Settings(_env_file=None)
    mailbox = Mailbox()
    app = create_app(settings, horse_pg_engine, mailbox)
    together = Barrier(2)

    def coordinated_update(
        database: Session,
        horse_id: UUID,
        owner_id: UUID,
        revision: UUID,
        changes: Mapping[str, object],
    ) -> HorseView:
        """Laisser les deux routes lire la révision avant leurs écritures SQL."""
        together.wait(timeout=10)
        return update_owned_horse(database, horse_id, owner_id, revision, changes)

    monkeypatch.setattr(horse_api, "update_owned_horse", coordinated_update)
    headers = {"Origin": settings.public_web_url}
    with (
        TestClient(app, client=(f"{label}-a", 50000), headers=headers) as first,
        TestClient(app, client=(f"{label}-b", 50001), headers=headers) as second,
    ):
        try:
            register_verified(first, mailbox, email)
            assert login(first, email).status_code == 200
            assert login(second, email).status_code == 200
            created = post(first, "/horses", {"name": "Avant", "notes": "Note initiale"})
            assert created.status_code == 201
            horse = created.json()

            with ThreadPoolExecutor(max_workers=2) as pool:
                name = pool.submit(put, first, horse, {"name": "Après", "notes": "Note initiale"})
                notes = pool.submit(put, second, horse, {"name": "Avant", "notes": "Nouvelle note"})
                attempts = [name.result(timeout=15), notes.result(timeout=15)]

            assert sorted(result.status_code for result in attempts) == [200, 409]
            accepted = next(result.json() for result in attempts if result.status_code == 200)
            refused = next(result.json() for result in attempts if result.status_code == 409)
            assert refused["error"]["code"] == "horse_revision_conflict"
            assert accepted["revision"] != horse["revision"]
            assert first.get(f"/horses/{horse['id']}").json() == accepted
        finally:
            with Session(horse_pg_engine) as database, database.begin():
                owners = select(User.id).where(User.email == email)
                database.execute(delete(Horse).where(Horse.owner_id.in_(owners)))
                database.execute(delete(User).where(User.email == email))
