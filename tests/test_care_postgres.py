"""Vérifier le catalogue migré, les contraintes et la cascade réelle sur PostgreSQL.

Le rôle API limité crée seulement des comptes et chevaux fictifs identifiés par
un UUID propre à l'essai. Le nettoyage retire ces comptes et leur carnet ; aucun
retour de migration ni effacement global n'est exécuté sur cette base.
"""

import os
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.horses.models import Horse
from crin_serein.main import create_app
from tests.auth_support import Mailbox, csrf_headers, login, post, register_verified

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1",
        reason="Lancer database-tests pour PostgreSQL",
    ),
]


@pytest.fixture
def care_pg_engine() -> Iterator[Engine]:
    """Utiliser le compte API avec ses secrets montés par le service de tests."""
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


def test_migration_initializes_eight_stable_types(care_pg_engine: Engine) -> None:
    """Lire les données insérées par Alembic après son aller-retour dans la pile CI."""
    expected = {
        "marechal": "Maréchal",
        "vaccin": "Vaccin",
        "dentiste": "Dentiste",
        "osteo": "Ostéo",
        "vermifuge": "Vermifuge",
        "veterinaire": "Vétérinaire",
        "cure": "Cure",
        "autre": "Autre",
    }
    with Session(care_pg_engine) as database:
        types = database.scalars(select(CareType)).all()
        assert len(types) == 8
        assert {item.code: item.label for item in types} == expected
        assert all(
            item.id == uuid5(NAMESPACE_URL, f"crin-serein:care-types:{item.code}") for item in types
        )


def test_care_constraints_and_owned_horse_deletion(care_pg_engine: Engine) -> None:
    """Refuser un compte étranger puis effacer seulement les soins du cheval autorisé."""
    label = uuid4().hex
    emails = [f"care-{index}-{label}@example.com" for index in range(2)]
    settings = Settings(_env_file=None)
    mailbox = Mailbox()
    with TestClient(
        create_app(settings, care_pg_engine, mailbox),
        client=(label, 50000),
        headers={"Origin": settings.public_web_url},
    ) as client:
        try:
            register_verified(client, mailbox, emails[0])
            assert login(client, emails[0]).status_code == 200
            owner_id = UUID(client.get("/auth/me").json()["user"]["id"])
            horse_id = UUID(post(client, "/horses", {"name": "Serein"}).json()["id"])
            kept_horse_id = UUID(post(client, "/horses", {"name": "Autre"}).json()["id"])
            now = now_utc()
            with Session(care_pg_engine) as database:
                cure = database.scalar(select(CareType).where(CareType.code == "cure"))
                assert cure is not None
                values: dict[str, Any] = {
                    "horse_id": horse_id,
                    "care_type_id": cure.id,
                    "care_date": now.date(),
                    "created_at": now,
                    "updated_at": now,
                }
                database.add_all(
                    [
                        CareEvent(**values),
                        CareEvent(
                            **values, end_date=now.date() + timedelta(days=10), price=Decimal("0")
                        ),
                    ]
                )
                kept = CareEvent(
                    **(values | {"horse_id": kept_horse_id, "price": Decimal("99999999.99")})
                )
                database.add(kept)
                database.commit()
                kept_id = kept.id
                assert kept.price == Decimal("99999999.99")
                assert set(
                    database.scalars(select(CareEvent.price).where(CareEvent.horse_id == horse_id))
                ) == {None, Decimal("0.00")}
                for invalid in (
                    {"horse_id": uuid4()},
                    {"care_type_id": uuid4()},
                    {"end_date": now.date() - timedelta(days=1)},
                    {"professional": " "},
                    {"product": "x" * 101},
                    {"notes": "x" * 5001},
                    {"updated_at": now - timedelta(seconds=1)},
                    {"price": Decimal("-0.01")},
                    {"price": Decimal("NaN")},
                    {"price": Decimal("100000000")},
                ):
                    database.add(CareEvent(**(values | invalid)))
                    expected = (
                        DataError
                        if "product" in invalid or invalid.get("price") == Decimal("100000000")
                        else IntegrityError
                    )
                    with pytest.raises(expected):
                        database.commit()
                    database.rollback()
                assert (
                    len(
                        database.scalars(
                            select(CareEvent.id).where(CareEvent.horse_id == horse_id)
                        ).all()
                    )
                    == 2
                )
            assert post(client, "/auth/logout", {}).status_code == 204
            register_verified(client, mailbox, emails[1])
            assert login(client, emails[1]).status_code == 200
            headers = {**csrf_headers(client), "Content-Type": "application/json"}
            assert client.delete(f"/horses/{horse_id}", headers=headers).status_code == 404
            assert post(client, "/auth/logout", {}).status_code == 204
            assert login(client, emails[0]).status_code == 200
            headers = {**csrf_headers(client), "Content-Type": "application/json"}
            assert client.delete(f"/horses/{horse_id}", headers=headers).status_code == 204
            with Session(care_pg_engine) as database:
                assert (
                    database.scalars(
                        select(CareEvent.id).where(CareEvent.horse_id == horse_id)
                    ).all()
                    == []
                )
                assert database.get(CareEvent, kept_id) is not None
                assert database.get(Horse, kept_horse_id) is not None
                assert database.get(User, owner_id) is not None
                assert len(database.scalars(select(CareType.id)).all()) == 8
        finally:
            with Session(care_pg_engine) as database:
                owners = select(User.id).where(User.email.in_(emails))
                database.execute(delete(Horse).where(Horse.owner_id.in_(owners)))
                database.execute(delete(User).where(User.email.in_(emails)))
                database.commit()


def test_postgres_search_accents_literals_filters_and_owner(care_pg_engine: Engine) -> None:
    """Exercer les fonctions natives sous le rôle API, sans extension ni lecture étrangère."""
    label = uuid4().hex
    emails = [f"care-search-{index}-{label}@example.com" for index in range(2)]
    settings = Settings(_env_file=None)
    mailbox = Mailbox()
    with TestClient(
        create_app(settings, care_pg_engine, mailbox),
        client=(label, 50000),
        headers={"Origin": settings.public_web_url},
    ) as client:
        try:
            register_verified(client, mailbox, emails[0])
            assert login(client, emails[0]).status_code == 200
            types = {item["code"]: item["id"] for item in client.get("/care-types").json()}
            horse_id = post(client, "/horses", {"name": "Serein"}).json()["id"]
            path = f"/horses/{horse_id}/care-events"
            values = {
                "care_type_id": types["cure"],
                "care_date": "2020-01-01",
                "professional": "ÉLODIE Camille",
                "product": "Argile Cœur",
                "notes": "E\u0301tat amélioré, œdème, lot_1, remise 50%, a/b.",
            }
            created = post(client, path, values)
            assert created.status_code == 201
            expected = created.json()
            post(
                client,
                path,
                values | {"professional": "Autre", "product": None, "notes": "lot-1 50X ab"},
            )
            post(client, path, values | {"professional": None, "product": None, "notes": None})
            for route in (path, "/care-events"):
                for query in (
                    "elodie",
                    "ÉLODIE",
                    "etat",
                    "oedeme",
                    "coeur",
                    "camille argile",
                    "  ARGILE\tœdème  ",
                    "50%",
                    "lot_1",
                    "a/b",
                ):
                    response = client.get(route, params={"q": query})
                    assert response.status_code == 200, response.text
                    assert response.json() == [expected]
                assert client.get(route, params={"q": "' OR 1=1 --"}).json() == []
            assert client.get(
                "/care-events",
                params={"horse_id": horse_id, "care_type_id": types["cure"], "q": "argile"},
            ).json() == [expected]
            assert (
                client.get(path, params={"care_type_id": types["marechal"], "q": "argile"}).json()
                == []
            )
            assert post(client, "/auth/logout", {}).status_code == 204
            register_verified(client, mailbox, emails[1])
            assert login(client, emails[1]).status_code == 200
            assert client.get("/care-events", params={"q": "camille argile"}).json() == []
            assert client.get(path, params={"q": "argile"}).status_code == 404
            assert (
                client.get("/care-events", params={"horse_id": horse_id, "q": "argile"}).status_code
                == 404
            )
        finally:
            with Session(care_pg_engine) as database:
                owners = select(User.id).where(User.email.in_(emails))
                database.execute(delete(Horse).where(Horse.owner_id.in_(owners)))
                database.execute(delete(User).where(User.email.in_(emails)))
                database.commit()


def test_postgres_care_api_journey(care_pg_engine: Engine) -> None:
    """Suivre les six routes avec la base migrée, le rôle API et deux comptes fictifs."""
    label = uuid4().hex
    emails = [f"care-api-{index}-{label}@example.com" for index in range(2)]
    settings = Settings(_env_file=None)
    mailbox = Mailbox()
    with TestClient(
        create_app(settings, care_pg_engine, mailbox),
        client=(label, 50000),
        headers={"Origin": settings.public_web_url},
    ) as client:
        try:
            register_verified(client, mailbox, emails[0])
            assert login(client, emails[0]).status_code == 200
            types = {item["code"]: item["id"] for item in client.get("/care-types").json()}
            assert len(types) == 8
            horse_id = post(client, "/horses", {"name": "Serein"}).json()["id"]
            kept_horse = post(client, "/horses", {"name": "Autre"}).json()["id"]
            path = f"/horses/{horse_id}/care-events"
            now = now_utc()
            values = {
                "care_type_id": types["cure"],
                "care_date": now.date().isoformat(),
                "end_date": (now.date() + timedelta(days=10)).isoformat(),
                "professional": "  Camille  ",
                "notes": "  Note PostgreSQL  ",
                "price": "0.10",
            }
            created = post(client, path, values)
            assert created.status_code == 201
            care = created.json()
            detail = f"{path}/{care['id']}"
            assert created.headers["Location"] == detail
            assert client.get(detail).json() == care
            assert care["price"] == "0.10"
            assert client.get(path, params={"care_type_id": types["cure"]}).json() == [care]
            assert client.get("/care-events").json() == [care]
            assert client.get(
                "/care-events", params={"horse_id": horse_id, "care_type_id": types["cure"]}
            ).json() == [care]
            with Session(care_pg_engine) as database:
                saved = database.get(CareEvent, UUID(care["id"]))
                assert saved is not None and str(saved.horse_id) == horse_id
                assert saved.professional == "Camille" and saved.notes == "Note PostgreSQL"
                assert saved.care_date == now.date()
                assert saved.price == Decimal("0.10")
            for invalid in (
                {"care_date": (now.date() + timedelta(days=1)).isoformat()},
                {"care_type_id": str(uuid4())},
                {"care_type_id": types["marechal"]},
                {"end_date": (now.date() - timedelta(days=1)).isoformat()},
                {"price": "-0.01"},
                {"price": "0.101"},
            ):
                rejected = post(client, path, values | invalid)
                assert rejected.status_code == 422
                assert rejected.headers["Cache-Control"] == "no-store"
            priced = client.put(
                detail, json=values | {"price": "120.30"}, headers=csrf_headers(client)
            )
            assert priced.status_code == 200 and priced.json()["price"] == "120.30"
            assert client.get(detail).json() == priced.json()
            refused = client.put(
                detail, json=values | {"price": "120.301"}, headers=csrf_headers(client)
            )
            assert refused.status_code == 422 and refused.json()["error"]["fields"] == ["price"]
            assert client.get(detail).json() == priced.json()
            replacement = {"care_type_id": types["marechal"], "care_date": "2020-01-01"}
            changed = client.put(detail, json=replacement, headers=csrf_headers(client))
            assert changed.status_code == 200
            updated = changed.json()
            assert updated["id"] == care["id"] and updated["created_at"] == care["created_at"]
            assert (
                updated["end_date"]
                is updated["professional"]
                is updated["notes"]
                is updated["price"]
                is None
            )
            assert client.get(path, params={"care_type_id": types["cure"]}).json() == []
            assert client.get(path, params={"care_type_id": types["marechal"]}).json() == [updated]
            kept_path = f"/horses/{kept_horse}/care-events"
            kept = post(client, kept_path, replacement).json()
            assert {item["id"] for item in client.get("/care-events").json()} == {
                updated["id"],
                kept["id"],
            }
            assert post(client, "/auth/logout", {}).status_code == 204
            register_verified(client, mailbox, emails[1])
            assert login(client, emails[1]).status_code == 200
            assert client.get("/care-events").json() == []
            assert client.get("/care-events", params={"horse_id": horse_id}).status_code == 404
            assert client.get(path).status_code == 404
            assert client.get(detail).status_code == 404
            assert post(client, path, replacement).status_code == 404
            assert (
                client.put(detail, json=replacement, headers=csrf_headers(client)).status_code
                == 404
            )
            assert (
                client.delete(
                    detail, headers={**csrf_headers(client), "Content-Type": "application/json"}
                ).status_code
                == 404
            )
            assert post(client, "/auth/logout", {}).status_code == 204
            assert login(client, emails[0]).status_code == 200
            assert client.get(detail).json() == updated
            deleted = client.delete(
                detail, headers={**csrf_headers(client), "Content-Type": "application/json"}
            )
            assert deleted.status_code == 204 and deleted.content == b""
            assert client.get(path).json() == []
            assert client.get(f"/horses/{horse_id}").status_code == 200
            assert client.get(kept_path).json() == [kept]
            assert client.get("/care-events").json() == [kept]
            assert len(client.get("/care-types").json()) == 8
        finally:
            with Session(care_pg_engine) as database:
                owners = select(User.id).where(User.email.in_(emails))
                database.execute(delete(Horse).where(Horse.owner_id.in_(owners)))
                database.execute(delete(User).where(User.email.in_(emails)))
                database.commit()
