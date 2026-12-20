"""Exercer les contrats HTTP des soins avec sessions réelles et données éphémères.

Les types sont préparés uniquement dans la base SQLite du scénario. PostgreSQL
vérifie séparément le catalogue migré, la persistance et les références réelles.
Les erreurs contrôlent aussi l'absence d'écriture et de données privées exposées.

Les filtres, la propriété et les validations sont exercés par les mêmes routes que le
web. Les montants exacts, dates et champs facultatifs sont relus après écriture afin de
distinguer une simple réponse réussie d'une persistance conforme.
"""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crin_serein.auth.models import AuthSession
from crin_serein.auth.security import now_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.core.config import Settings
from tests.auth_support import (
    Mailbox,
    assert_protected_delete,
    csrf_headers,
    delete_revision,
    login,
    post,
    register_verified,
)


@pytest.fixture
def care_types(database_engine: Engine) -> dict[str, str]:
    """Préparer les huit références fictives ; le serveur de production utilise Alembic."""
    catalog = {
        "marechal": "Maréchal",
        "vaccin": "Vaccin",
        "dentiste": "Dentiste",
        "osteo": "Ostéo",
        "vermifuge": "Vermifuge",
        "veterinaire": "Vétérinaire",
        "cure": "Cure",
        "autre": "Autre",
    }
    ids = {code: uuid5(NAMESPACE_URL, f"crin-serein:care-types:{code}") for code in catalog}
    with Session(database_engine) as database:
        database.add_all(
            [CareType(id=ids[code], code=code, label=label) for code, label in catalog.items()]
        )
        database.commit()
    return {code: str(identifier) for code, identifier in ids.items()}


@pytest.fixture
def care_client(
    auth_client: TestClient, mailbox: Mailbox, care_types: dict[str, str]
) -> TestClient:
    """Ouvrir un compte vérifié après préparation du catalogue propre au scénario."""
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    return auth_client


@pytest.fixture
def horse_id(care_client: TestClient) -> str:
    """Créer le cheval par sa route privée avant de manipuler son historique."""
    response = post(care_client, "/horses", {"name": "Serein"})
    assert response.status_code == 201
    return str(response.json()["id"])


def care_input(care_types: dict[str, str], **changes: Any) -> dict[str, Any]:
    """Fournir une date passée fixe et laisser chaque scénario préciser ses variations."""
    return {"care_type_id": care_types["cure"], "care_date": "2020-01-01", **changes}


def put_care(client: TestClient, path: str, payload: dict[str, Any]) -> Any:
    """Remplacer le soin avec le jeton courant comme le fera le formulaire web."""
    return client.put(path, json=payload, headers=csrf_headers(client))


def test_complete_care_journey(
    care_client: TestClient, horse_id: str, care_types: dict[str, str], database_engine: Engine
) -> None:
    """Créer, relire, remplacer et supprimer en conservant la fiche et le catalogue."""
    path = f"/horses/{horse_id}/care-events"
    catalog = care_client.get("/care-types")
    assert catalog.status_code == 200
    assert catalog.headers["Cache-Control"] == "no-store"
    assert {item["code"]: item["id"] for item in catalog.json()} == care_types
    assert care_client.get(path).json()["items"] == []
    future = (now_utc().date() + timedelta(days=10)).isoformat()
    response = post(
        care_client,
        path,
        care_input(
            care_types,
            end_date=future,
            professional="  Camille  ",
            product="  Produit  ",
            notes="  Premier paragraphe.\r\nSecond paragraphe.  ",
            price="85.50",
        ),
    )
    assert response.status_code == 201
    care = response.json()
    detail = f"{path}/{care['id']}"
    assert response.headers["Location"] == detail
    assert response.headers["Cache-Control"] == "no-store"
    assert care["horse_id"] == horse_id and care["end_date"] == future
    assert care["professional"] == "Camille" and care["product"] == "Produit"
    assert care["notes"] == "Premier paragraphe.\nSecond paragraphe."
    assert care["price"] == "85.50"
    assert "owner_id" not in care
    assert care_client.get(detail).json() == care
    assert care_client.get(path).json()["items"] == [care]
    changed = put_care(
        care_client,
        detail,
        care_input(care_types, care_type_id=care_types["marechal"], revision=care["revision"]),
    )
    assert changed.status_code == 200
    updated = changed.json()
    assert updated["id"] == care["id"] and updated["created_at"] == care["created_at"]
    assert updated["revision"] != care["revision"]
    assert updated["updated_at"] >= care["updated_at"]
    assert (
        updated["end_date"]
        is updated["professional"]
        is updated["product"]
        is updated["notes"]
        is updated["price"]
        is None
    )
    assert care_client.get(detail).json() == updated
    with Session(database_engine) as database:
        saved = database.get(CareEvent, UUID(care["id"]))
        assert saved is not None and str(saved.care_type_id) == care_types["marechal"]
        assert saved.end_date is None
        assert saved.price is None
    deleted = delete_revision(care_client, detail, updated["revision"])
    assert deleted.status_code == 204 and deleted.content == b""
    assert deleted.headers["Cache-Control"] == "no-store"
    assert care_client.get(detail).status_code == 404
    assert delete_revision(care_client, detail, updated["revision"]).status_code == 404
    assert care_client.get(path).json()["items"] == []
    assert care_client.get(f"/horses/{horse_id}").status_code == 200
    assert care_client.get("/care-types").json() == catalog.json()


def test_new_care_invalidates_only_its_horse_confirmation(
    care_client: TestClient, horse_id: str, care_types: dict[str, str]
) -> None:
    """Protéger l'ajout sans modifier le profil ni invalider les autres chevaux."""
    path = f"/horses/{horse_id}"
    initial = care_client.get(path).json()
    other = post(care_client, "/horses", {"name": "Aurore"}).json()
    created = post(care_client, f"{path}/care-events", care_input(care_types))
    assert created.status_code == 201
    current = care_client.get(path).json()
    assert current["revision"] != initial["revision"]
    assert current == {**initial, "revision": current["revision"]}
    assert care_client.get(f"/horses/{other['id']}").json() == other

    # L'ancienne confirmation doit laisser la ligne et ses données intactes.
    refused = delete_revision(care_client, path, initial["revision"])
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "horse_revision_conflict"
    assert care_client.get(created.headers["Location"]).json() == created.json()

    # Un échec de validation ne crée aucune nouvelle révision à confirmer.
    invalid = care_input(care_types, care_type_id=str(uuid4()))
    assert post(care_client, f"{path}/care-events", invalid).status_code == 422
    assert care_client.get(path).json() == current
    assert delete_revision(care_client, path, current["revision"]).status_code == 204
    assert care_client.get(created.headers["Location"]).status_code == 404


def test_history_order_filter_and_duplicate_day(
    care_client: TestClient, horse_id: str, care_types: dict[str, str]
) -> None:
    """Trier par date puis ajout, conserver les doublons et distinguer filtre vide et invalide."""
    path = f"/horses/{horse_id}/care-events"
    first = post(care_client, path, care_input(care_types)).json()
    recent = post(care_client, path, care_input(care_types, care_date="2020-02-01")).json()
    same_day = post(care_client, path, care_input(care_types)).json()
    marechal = post(
        care_client,
        path,
        care_input(
            care_types,
            care_type_id=care_types["marechal"],
            care_date="2019-12-31",
        ),
    ).json()
    assert care_client.get(path).json()["items"] == [recent, same_day, first, marechal]
    assert care_client.get(path, params={"care_type_id": care_types["cure"]}).json()["items"] == [
        recent,
        same_day,
        first,
    ]
    assert (
        care_client.get(path, params={"care_type_id": care_types["vaccin"]}).json()["items"] == []
    )
    for invalid in ("invalid", str(uuid4())):
        response = care_client.get(path, params={"care_type_id": invalid})
        assert response.status_code == 422
        assert response.json()["error"]["fields"] == ["care_type_id"]


@pytest.mark.parametrize("account_view", [True, False])
def test_history_pages_are_bounded_stable_and_filtered_before_count(
    care_client: TestClient,
    horse_id: str,
    care_types: dict[str, str],
    database_engine: Engine,
    account_view: bool,
) -> None:
    """Parcourir trois pages à dates égales et compter les filtres avant le découpage."""
    now = now_utc()
    with Session(database_engine) as database:
        database.add_all(
            [
                CareEvent(
                    id=UUID(int=index + 1),
                    horse_id=UUID(horse_id),
                    care_type_id=UUID(care_types["cure" if index < 30 else "marechal"]),
                    care_date=date(2020, 1, 1),
                    notes="Élodie argile" if index < 30 else None,
                    created_at=now,
                    updated_at=now,
                )
                for index in range(55)
            ]
        )
        database.commit()
    path = "/care-events" if account_view else f"/horses/{horse_id}/care-events"
    pages = [care_client.get(path, params={"offset": offset}).json() for offset in (0, 25, 50)]
    assert [len(page["items"]) for page in pages] == [25, 25, 5]
    assert all(page["total"] == 55 and page["limit"] == 25 for page in pages)
    assert [page["offset"] for page in pages] == [0, 25, 50]
    assert [item["id"] for page in pages for item in page["items"]] == [
        str(UUID(int=index + 1)) for index in range(55)
    ]
    filters = {"care_type_id": care_types["cure"], "q": "ELODIE argile", "offset": "25"}
    if account_view:
        filters["horse_id"] = horse_id
    filtered = care_client.get(path, params=filters)
    assert filtered.status_code == 200
    assert filtered.headers["Cache-Control"] == "no-store"
    assert filtered.json()["total"] == 30
    assert [item["id"] for item in filtered.json()["items"]] == [
        str(UUID(int=index)) for index in range(26, 31)
    ]
    assert care_client.get(path, params={"offset": 100}).json() == {
        "items": [],
        "total": 55,
        "offset": 100,
        "limit": 25,
    }
    assert care_client.get(path, params={"limit": 100}).json()["total"] == 55
    assert len(care_client.get(path, params={"limit": 100}).json()["items"]) == 55


@pytest.mark.parametrize("account_view", [True, False])
def test_history_period_filters_before_pagination(
    care_client: TestClient,
    horse_id: str,
    care_types: dict[str, str],
    database_engine: Engine,
    account_view: bool,
) -> None:
    """Relier le bilan annuel et mensuel à tous les soins, y compris au 29 février."""
    now = now_utc()
    values = [(date(2020, 2, 29), "cure")] * 30 + [
        (date(2020, 1, 31), "cure"),
        (date(2020, 3, 1), "cure"),
        (date(2019, 12, 31), "cure"),
        (date(2021, 1, 1), "cure"),
        (date(2020, 2, 29), "marechal"),
        (date(1, 1, 1), "cure"),
        (date(9999, 12, 31), "cure"),
    ]
    with Session(database_engine) as database:
        database.add_all(
            [
                CareEvent(
                    horse_id=UUID(horse_id),
                    care_type_id=UUID(care_types[code]),
                    care_date=day,
                    end_date=date(2020, 2, 29) if day == date(2019, 12, 31) else None,
                    notes="Camille Élodie",
                    created_at=now,
                    updated_at=now,
                )
                for day, code in values
            ]
        )
        database.commit()
    path = "/care-events" if account_view else f"/horses/{horse_id}/care-events"
    assert care_client.get(path, params={"year": 2020}).json()["total"] == 33
    filters = {
        "year": "2020",
        "month": "2",
        "care_type_id": care_types["cure"],
        "q": "camille elodie",
    }
    if account_view:
        filters["horse_id"] = horse_id
    first = care_client.get(path, params=filters).json()
    second = care_client.get(path, params=filters | {"offset": "25"}).json()
    assert first["total"] == second["total"] == 30
    assert len(first["items"]) == 25 and len(second["items"]) == 5
    assert len({item["id"] for item in first["items"] + second["items"]}) == 30
    assert all(item["care_date"] == "2020-02-29" for item in first["items"] + second["items"])
    # Une cure commencée en décembre reste rattachée à ce mois, même si elle se poursuit.
    assert care_client.get(path, params={"year": 2019, "month": 12}).json()["total"] == 1
    assert care_client.get(path, params={"year": 2020, "month": 4}).json()["total"] == 0
    for year, month in ((1, 1), (9999, 12)):
        assert care_client.get(path, params={"year": year, "month": month}).json()["total"] == 1


def test_history_rejects_invalid_periods(care_client: TestClient, horse_id: str) -> None:
    """Refuser les bornes et un mois sans année plutôt que d'élargir la sélection."""
    for path in ("/care-events", f"/horses/{horse_id}/care-events"):
        for params, field in (
            ({"year": "0"}, "year"),
            ({"year": "10000"}, "year"),
            ({"year": "2020.5"}, "year"),
            ({"year": "invalide"}, "year"),
            ({"year": "2020", "month": "0"}, "month"),
            ({"year": "2020", "month": "13"}, "month"),
            ({"year": "2020", "month": "2.5"}, "month"),
            ({"month": "2"}, "year"),
        ):
            response = care_client.get(path, params=params)
            assert response.status_code == 422
            assert response.json()["error"]["fields"] == [field]
            assert response.headers["Cache-Control"] == "no-store"


def test_history_pagination_rejects_invalid_bounds(care_client: TestClient, horse_id: str) -> None:
    """Refuser une page négative, une taille excessive et les valeurs non entières."""
    for path in ("/care-events", f"/horses/{horse_id}/care-events"):
        for field, value in (
            ("offset", "-1"),
            ("offset", "2147483648"),
            ("offset", "invalide"),
            ("limit", "0"),
            ("limit", "101"),
            ("limit", "1.5"),
        ):
            response = care_client.get(path, params={field: value})
            assert response.status_code == 422
            assert response.json()["error"]["fields"] == [field]
            assert response.headers["Cache-Control"] == "no-store"


def test_expenses_cover_all_pages_and_keep_exact_monthly_totals(
    care_client: TestClient, horse_id: str, care_types: dict[str, str], database_engine: Engine
) -> None:
    """Additionner au-delà de 25 soins, conserver le gratuit et les années hors filtre."""
    path = f"/horses/{horse_id}/care-events"
    now = now_utc()
    with Session(database_engine) as database:
        database.add_all(
            [
                CareEvent(
                    horse_id=UUID(horse_id),
                    care_type_id=UUID(care_types["cure"]),
                    care_date=date(2020, 1, 1),
                    price=Decimal("0.10"),
                    created_at=now,
                    updated_at=now,
                )
                for _ in range(30)
            ]
        )
        database.commit()
    post(care_client, path, care_input(care_types, price="0.20"))
    post(care_client, path, care_input(care_types, price="0.00"))
    post(care_client, path, care_input(care_types, price=None))
    post(
        care_client,
        path,
        care_input(care_types, care_date="2019-12-31", end_date="2020-02-01", price="85.50"),
    )
    post(
        care_client,
        path,
        care_input(
            care_types,
            care_date="2020-02-01",
            care_type_id=care_types["marechal"],
            price="99999999.99",
        ),
    )
    post(
        care_client,
        path,
        care_input(
            care_types,
            care_date="2020-02-02",
            care_type_id=care_types["marechal"],
            price="99999999.99",
        ),
    )
    selected = care_client.get(
        "/care-events/expenses",
        params={"year": 2020, "horse_id": horse_id, "care_type_id": care_types["cure"]},
    )
    assert selected.status_code == 200
    assert selected.headers["Cache-Control"] == "no-store"
    assert selected.json()["years"] == [2020, 2019]
    assert selected.json()["months"][0] == {
        "month": 1,
        "total": "3.20",
        "care_count": 33,
        "priced_count": 32,
    }
    assert selected.json()["months"][1:] == [
        {"month": month, "total": "0.00", "care_count": 0, "priced_count": 0}
        for month in range(2, 13)
    ]
    all_types = care_client.get("/care-events/expenses", params={"year": 2020}).json()
    assert all_types["months"][1]["total"] == "199999999.98"
    previous = care_client.get("/care-events/expenses", params={"year": 2019}).json()
    assert previous["months"][11]["total"] == "85.50"
    assert all(month["total"] == "0.00" for month in previous["months"][:11])
    empty = care_client.get("/care-events/expenses", params={"year": 9999}).json()
    assert empty["year"] == 9999 and empty["years"] == [2020, 2019]
    assert all(month["care_count"] == 0 for month in empty["months"])


def test_expenses_validate_filters_and_exclude_foreign_accounts(
    care_client: TestClient,
    horse_id: str,
    care_types: dict[str, str],
    mailbox: Mailbox,
    settings: Settings,
) -> None:
    """Protéger les montants, les années et les filtres avec les droits du carnet."""
    post(care_client, f"/horses/{horse_id}/care-events", care_input(care_types, price="85.50"))
    for field, value in (
        ("year", "0"),
        ("year", "10000"),
        ("year", "2020.5"),
        ("care_type_id", str(uuid4())),
    ):
        response = care_client.get("/care-events/expenses", params={"year": "2020", field: value})
        assert response.status_code == 422 and response.json()["error"]["fields"] == [field]
    with TestClient(care_client.app, headers={"Origin": settings.public_web_url}) as other:
        assert other.get("/care-events/expenses", params={"year": 2020}).status_code == 401
        register_verified(other, mailbox, "autre@example.com")
        assert login(other, "autre@example.com").status_code == 200
        response = other.get("/care-events/expenses", params={"year": 2020})
        assert response.status_code == 200 and response.json()["years"] == []
        assert all(
            month["care_count"] == 0 and month["total"] == "0.00"
            for month in response.json()["months"]
        )
        assert (
            other.get(
                "/care-events/expenses", params={"year": 2020, "horse_id": horse_id}
            ).status_code
            == 404
        )


def test_account_care_history_combines_both_filters(
    care_client: TestClient, horse_id: str, care_types: dict[str, str]
) -> None:
    """Regrouper les chevaux, trier leurs soins et combiner cheval et type."""
    assert care_client.get("/care-events").json()["items"] == []
    second_horse = post(care_client, "/horses", {"name": "Rivage"}).json()["id"]
    first = post(
        care_client, f"/horses/{horse_id}/care-events", care_input(care_types, price="85.50")
    ).json()
    recent = post(
        care_client,
        f"/horses/{second_horse}/care-events",
        care_input(care_types, care_date="2020-02-01", care_type_id=care_types["marechal"]),
    ).json()
    cure = post(care_client, f"/horses/{second_horse}/care-events", care_input(care_types)).json()
    response = care_client.get("/care-events")
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json()["items"] == [recent, cure, first]
    assert care_client.get("/care-events", params={"horse_id": horse_id}).json()["items"] == [first]
    assert care_client.get("/care-events", params={"care_type_id": care_types["cure"]}).json()[
        "items"
    ] == [
        cure,
        first,
    ]
    assert care_client.get(
        "/care-events", params={"horse_id": second_horse, "care_type_id": care_types["cure"]}
    ).json()["items"] == [cure]
    assert (
        care_client.get(
            "/care-events", params={"horse_id": horse_id, "care_type_id": care_types["marechal"]}
        ).json()["items"]
        == []
    )
    for field in ("horse_id", "care_type_id"):
        invalid = care_client.get("/care-events", params={field: "invalid"})
        assert invalid.status_code == 422 and invalid.json()["error"]["fields"] == [field]
        assert invalid.headers["Cache-Control"] == "no-store"
    unknown_type = care_client.get("/care-events", params={"care_type_id": str(uuid4())})
    assert unknown_type.status_code == 422
    assert unknown_type.json()["error"]["fields"] == ["care_type_id"]


def test_account_care_history_excludes_foreign_accounts(
    care_client: TestClient,
    horse_id: str,
    care_types: dict[str, str],
    mailbox: Mailbox,
    settings: Settings,
) -> None:
    """Ne jamais retourner les soins d'autrui, même avec un type partagé."""
    private_care = post(
        care_client, f"/horses/{horse_id}/care-events", care_input(care_types, notes="Privé")
    ).json()
    with TestClient(care_client.app, headers={"Origin": settings.public_web_url}) as other:
        register_verified(other, mailbox, "autre@example.com")
        assert login(other, "autre@example.com").status_code == 200
        assert other.get("/care-events").json()["items"] == []
        own_horse = post(other, "/horses", {"name": "Autre"}).json()["id"]
        own_care = post(other, f"/horses/{own_horse}/care-events", care_input(care_types)).json()
        assert other.get("/care-events").json()["items"] == [own_care]
        assert other.get("/care-events", params={"q": "prive"}).json()["items"] == []
        assert care_client.get("/care-events", params={"q": "PRIVÉ"}).json()["items"] == [
            private_care
        ]
        assert other.get("/care-events", params={"care_type_id": care_types["cure"]}).json()[
            "items"
        ] == [own_care]
        foreign = other.get("/care-events", params={"horse_id": horse_id})
        missing = other.get("/care-events", params={"horse_id": str(uuid4())})
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json() == missing.json()
        assert foreign.headers["Cache-Control"] == "no-store"
        assert care_client.get("/care-events").json()["items"] == [private_care]


@pytest.mark.parametrize("account_view", [True, False])
@pytest.mark.parametrize(
    "query",
    ["cam", "ÉLODIE", "argile", "oedeme", "COEUR", "camille argile", "  ARGILE\tœdème  "],
)
def test_search_matches_all_words_across_text_fields(
    care_client: TestClient,
    horse_id: str,
    care_types: dict[str, str],
    account_view: bool,
    query: str,
) -> None:
    """Chercher les trois champs, accents composés ou séparés, fragments et mots cumulés."""
    path = f"/horses/{horse_id}/care-events"
    expected = post(
        care_client,
        path,
        care_input(
            care_types,
            professional="Camille ÉLODIE",
            product="Argile Cœur",
            notes="Œdème ; e\u0301tat amélioré.",
        ),
    ).json()
    post(care_client, path, care_input(care_types, product="Argile", notes="Sans autre mot"))
    post(care_client, path, care_input(care_types))
    response = care_client.get("/care-events" if account_view else path, params={"q": query})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    if query == "argile":
        assert expected["id"] in {item["id"] for item in response.json()["items"]}
        assert response.json()["total"] == 2
    else:
        assert response.json()["items"] == [expected]
    assert care_client.get(path, params={"q": "eTAT"}).json()["items"] == [expected]
    assert care_client.get(path, params={"q": "camille absent"}).json()["items"] == []


def test_search_combines_horse_type_and_preserves_date_order(
    care_client: TestClient, horse_id: str, care_types: dict[str, str]
) -> None:
    """Cumuler les filtres et remettre toute la liste pour une recherche vide ou blanche."""
    path = f"/horses/{horse_id}/care-events"
    first = post(care_client, path, care_input(care_types, professional="Camille")).json()
    recent = post(
        care_client,
        path,
        care_input(
            care_types,
            professional="Camille",
            care_date="2020-02-01",
            care_type_id=care_types["marechal"],
        ),
    ).json()
    second_horse = post(care_client, "/horses", {"name": "Autre"}).json()["id"]
    post(
        care_client,
        f"/horses/{second_horse}/care-events",
        care_input(care_types, professional="Camille"),
    )
    filters = {"horse_id": horse_id, "care_type_id": care_types["cure"], "q": "camille"}
    assert care_client.get("/care-events", params=filters).json()["items"] == [first]
    assert care_client.get(path, params={"q": "camille"}).json()["items"] == [recent, first]
    assert care_client.get(
        path, params={"care_type_id": care_types["cure"], "q": "camille"}
    ).json()["items"] == [first]
    for query in ("", " \t\n ", " " * 200):
        assert care_client.get(path, params={"q": query}).json()["items"] == [recent, first]


@pytest.mark.parametrize("query", ["50%", "lot_1", "a/b", "' OR 1=1 --", "\\"])
def test_search_treats_sql_characters_as_literal_text(
    care_client: TestClient, horse_id: str, care_types: dict[str, str], query: str
) -> None:
    """Empêcher les jokers et caractères spéciaux d'élargir une recherche."""
    path = f"/horses/{horse_id}/care-events"
    expected = post(care_client, path, care_input(care_types, notes=f"Valeur {query}")).json()
    post(care_client, path, care_input(care_types, notes="50X lot-1 ab Valeur"))
    for route in (path, "/care-events"):
        assert care_client.get(route, params={"q": query}).json()["items"] == [expected]


@pytest.mark.parametrize("query", ["x" * 201, "texte\x00"])
def test_search_rejects_unbounded_or_invalid_text(
    care_client: TestClient, horse_id: str, query: str
) -> None:
    """Borner la saisie et signaler q avant de transmettre un texte nul à PostgreSQL."""
    for route in (f"/horses/{horse_id}/care-events", "/care-events"):
        response = care_client.get(route, params={"q": query})
        assert response.status_code == 422
        assert response.json()["error"]["fields"] == ["q"]
        assert response.headers["Cache-Control"] == "no-store"


def test_optional_empty_fields_and_exact_text_limits(
    care_client: TestClient, horse_id: str, care_types: dict[str, str]
) -> None:
    """Normaliser le vide, accepter les limites exactes et conserver la date du jour UTC."""
    path = f"/horses/{horse_id}/care-events"
    response = post(
        care_client,
        path,
        care_input(
            care_types,
            care_date=now_utc().date().isoformat(),
            end_date=" ",
            professional=" \t ",
            product="",
            notes=" \n ",
            price=" \t ",
        ),
    )
    assert response.status_code == 201
    data = response.json()
    assert all(
        data[field] is None for field in ("end_date", "professional", "product", "notes", "price")
    )
    assert (
        post(
            care_client,
            path,
            care_input(
                care_types,
                end_date="2020-01-01",
                professional="é" * 100,
                product="p" * 100,
                notes="n" * 5000,
            ),
        ).status_code
        == 201
    )


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        (0, "0.00"),
        ("0.01", "0.01"),
        (85, "85.00"),
        (12.5, "12.50"),
        (" 85.50 ", "85.50"),
        ("12.340", "12.34"),
        ("99999999.99", "99999999.99"),
        (None, None),
    ],
)
def test_price_remains_exact_in_create_read_and_update(
    care_client: TestClient,
    horse_id: str,
    care_types: dict[str, str],
    database_engine: Engine,
    price: str | int | float | None,
    expected: str | None,
) -> None:
    """Conserver les centimes, distinguer le gratuit du vide et garder la valeur sur refus."""
    path = f"/horses/{horse_id}/care-events"
    created = post(care_client, path, care_input(care_types, price=price))
    assert created.status_code == 201
    care = created.json()
    detail = f"{path}/{care['id']}"
    assert care["price"] == expected
    assert care_client.get(detail).json() == care
    assert care_client.get(path).json()["items"] == [care]
    with Session(database_engine) as database:
        saved = database.get(CareEvent, UUID(care["id"]))
        assert saved is not None
        assert saved.price == (Decimal(expected) if expected is not None else None)

    # Une modification trop précise doit être refusée avant l'arrondi SQL.
    rejected = put_care(
        care_client, detail, care_input(care_types, price="85.501", revision=care["revision"])
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["fields"] == ["price"]
    assert care_client.get(detail).json() == care
    changed = put_care(
        care_client, detail, care_input(care_types, price="120.30", revision=care["revision"])
    )
    assert changed.status_code == 200 and changed.json()["price"] == "120.30"
    assert care_client.get(detail).json() == changed.json()
    cleared = put_care(
        care_client, detail, care_input(care_types, price=None, revision=changed.json()["revision"])
    )
    assert cleared.status_code == 200 and cleared.json()["price"] is None


@pytest.mark.parametrize(
    ("changes", "fields"),
    [
        ({"care_type_id": "invalid"}, ["care_type_id"]),
        ({"care_type_id": str(uuid4())}, ["care_type_id"]),
        ({"care_date": None}, ["care_date"]),
        ({"care_date": ""}, ["care_date"]),
        ({"care_date": "2020-02-30"}, ["care_date"]),
        ({"care_date": "9999-12-31"}, ["care_date"]),
        ({"care_date": 1577836800}, ["care_date"]),
        ({"care_date": "2020-01-01T00:00:00Z"}, ["care_date"]),
        ({"end_date": "2019-12-31"}, ["end_date"]),
        ({"end_date": "2020-02-30"}, ["end_date"]),
        ({"end_date": 0}, ["end_date"]),
        ({"end_date": "2020-01-02T00:00:00Z"}, ["end_date"]),
        ({"professional": "x" * 101}, ["professional"]),
        ({"professional": "Texte\ninterdit"}, ["professional"]),
        ({"product": "x" * 101}, ["product"]),
        ({"product": 10}, ["product"]),
        ({"notes": "x" * 5001}, ["notes"]),
        ({"notes": "Texte\x00interdit"}, ["notes"]),
        ({"price": "-0.01"}, ["price"]),
        ({"price": "85.501"}, ["price"]),
        ({"price": 85.501}, ["price"]),
        ({"price": "100000000"}, ["price"]),
        ({"price": "NaN"}, ["price"]),
        ({"price": "Infinity"}, ["price"]),
        ({"price": "-Infinity"}, ["price"]),
        ({"price": True}, ["price"]),
        ({"price": "montant privé invalide"}, ["price"]),
        ({"price": "85,50"}, ["price"]),
        ({"price": []}, ["price"]),
        ({"owner_id": str(uuid4())}, []),
        ({"id": str(uuid4())}, []),
        ({"horse_id": str(uuid4())}, ["horse_id"]),
        ({"created_at": "2020-01-01T00:00:00Z"}, []),
    ],
)
def test_invalid_input_never_persists(
    care_client: TestClient,
    horse_id: str,
    care_types: dict[str, str],
    changes: dict[str, Any],
    fields: list[str],
) -> None:
    """Rendre les seuls noms de champs connus, sans valeurs privées ni erreurs de naissance."""
    path = f"/horses/{horse_id}/care-events"
    response = post(care_client, path, care_input(care_types, **changes))
    assert response.status_code == 422
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "error": {
            "code": "validation_error",
            "message": "Vérifiez les informations saisies dans le formulaire.",
            "fields": fields,
        }
    }
    assert care_client.get(path).json()["items"] == []


def test_required_fields_and_cure_only_end_date(
    care_client: TestClient, horse_id: str, care_types: dict[str, str]
) -> None:
    """Exiger le type et la date ; changer de type doit retirer explicitement la fin de cure."""
    path = f"/horses/{horse_id}/care-events"
    for field in ("care_type_id", "care_date"):
        values = care_input(care_types)
        del values[field]
        response = post(care_client, path, values)
        assert response.status_code == 422 and response.json()["error"]["fields"] == [field]
    care = post(care_client, path, care_input(care_types, end_date="2020-01-02")).json()
    detail = f"{path}/{care['id']}"
    wrong = care_input(care_types, care_type_id=care_types["marechal"], end_date="2020-01-02")
    for response in (
        post(care_client, path, wrong),
        put_care(care_client, detail, wrong | {"revision": care["revision"]}),
    ):
        assert response.status_code == 422 and response.json()["error"]["fields"] == ["end_date"]
    assert care_client.get(detail).json() == care


def test_stale_care_update_preserves_the_saved_change(
    care_client: TestClient, horse_id: str, care_types: dict[str, str]
) -> None:
    """Exiger une révision et refuser le brouillon ouvert avant une autre sauvegarde."""
    path = f"/horses/{horse_id}/care-events"
    initial = post(care_client, path, care_input(care_types)).json()
    detail = f"{path}/{initial['id']}"
    draft = care_input(care_types, notes="Mon brouillon")
    for payload in (draft, draft | {"revision": "invalide"}):
        invalid = put_care(care_client, detail, payload)
        assert invalid.status_code == 422 and invalid.json()["error"]["fields"] == ["revision"]

    first = put_care(
        care_client, detail, care_input(care_types, price="85.50", revision=initial["revision"])
    )
    assert first.status_code == 200
    current = first.json()
    assert current["revision"] != initial["revision"]
    stale = put_care(care_client, detail, draft | {"revision": initial["revision"]})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "care_revision_conflict"
    assert_protected_delete(care_client, detail, initial["revision"], "care_revision_conflict")
    assert care_client.get(detail).json() == current

    latest = put_care(
        care_client, detail, draft | {"revision": current["revision"], "price": current["price"]}
    )
    assert latest.status_code == 200 and latest.json()["notes"] == "Mon brouillon"
    assert latest.json()["price"] == "85.50" and latest.json()["revision"] != current["revision"]


def test_wrong_horse_and_foreign_account_cannot_access_care(
    care_client: TestClient,
    horse_id: str,
    care_types: dict[str, str],
    mailbox: Mailbox,
    settings: Settings,
) -> None:
    """Refuser les identifiants croisés et garder le même 404 que pour un soin absent."""
    path = f"/horses/{horse_id}/care-events"
    care = post(care_client, path, care_input(care_types)).json()
    detail = f"{path}/{care['id']}"
    missing = care_client.get(f"{path}/{uuid4()}")
    other_horse = post(care_client, "/horses", {"name": "Autre"}).json()["id"]
    wrong_detail = f"/horses/{other_horse}/care-events/{care['id']}"
    payload = care_input(care_types, revision=care["revision"])
    for response in (
        care_client.get(wrong_detail),
        put_care(care_client, wrong_detail, payload),
        delete_revision(care_client, wrong_detail, care["revision"]),
    ):
        assert response.status_code == 404 and response.json() == missing.json()
    with TestClient(care_client.app, headers={"Origin": settings.public_web_url}) as other:
        register_verified(other, mailbox, "autre@example.com")
        assert login(other, "autre@example.com").status_code == 200
        missing_horse = other.get(f"/horses/{uuid4()}/care-events")
        for response in (other.get(path), post(other, path, care_input(care_types))):
            assert response.status_code == 404 and response.json() == missing_horse.json()
        for response in (
            other.get(detail),
            put_care(other, detail, payload),
            delete_revision(other, detail, care["revision"]),
        ):
            assert response.status_code == 404 and response.json() == missing.json()
        # Le client secondaire partage le lifespan et le moteur SQLite : vérifier
        # le soin du responsable avant sa fermeture, qui libère cette base en mémoire.
        assert care_client.get(detail).json() == care


def test_mutations_require_csrf_origin_and_json(
    care_client: TestClient, horse_id: str, care_types: dict[str, str]
) -> None:
    """Exercer les trois gardes avant toute création, modification ou suppression."""
    path = f"/horses/{horse_id}/care-events"
    care = post(care_client, path, care_input(care_types)).json()
    detail = f"{path}/{care['id']}"
    for method, target in (("POST", path), ("PUT", detail), ("DELETE", detail)):
        payload = care_input(care_types)
        if method == "PUT":
            payload["revision"] = care["revision"]
        assert care_client.request(method, target, json=payload).status_code == 403
        assert (
            care_client.request(
                method,
                target,
                json=payload,
                headers={**csrf_headers(care_client), "Origin": "https://autre.example.com"},
            ).status_code
            == 403
        )
        assert (
            care_client.request(
                method,
                target,
                content="care_date=2020-01-01",
                headers={
                    **csrf_headers(care_client),
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            ).status_code
            == 415
        )
    assert care_client.get(path).json()["items"] == [care]


def test_absent_expired_and_revoked_sessions_are_rejected(
    auth_client: TestClient, mailbox: Mailbox, care_types: dict[str, str], database_engine: Engine
) -> None:
    """Protéger le catalogue et les cinq opérations, y compris après une expiration."""
    path = f"/horses/{uuid4()}/care-events"
    detail = f"{path}/{uuid4()}"
    payload = care_input(care_types, revision=str(uuid4()))
    for target in ("/care-types", "/care-events", path, detail):
        assert auth_client.get(target).status_code == 401
    assert post(auth_client, path, care_input(care_types)).status_code == 401
    assert put_care(auth_client, detail, payload).status_code == 401
    assert delete_revision(auth_client, detail, payload["revision"]).status_code == 401
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    with Session(database_engine) as database:
        current = database.scalar(select(AuthSession).where(AuthSession.user_id.is_not(None)))
        assert current is not None
        current.last_seen_at = now_utc() - timedelta(hours=2)
        database.commit()
    for target in ("/care-types", "/care-events", path, detail):
        assert auth_client.get(target).status_code == 401
    assert post(auth_client, path, care_input(care_types)).status_code == 401
    assert put_care(auth_client, detail, payload).status_code == 401
    assert delete_revision(auth_client, detail, payload["revision"]).status_code == 401
    assert login(auth_client).status_code == 200
    assert post(auth_client, "/auth/logout", {}).status_code == 204
    assert auth_client.get("/care-types").status_code == 401
    assert auth_client.get("/care-events").status_code == 401


@pytest.mark.parametrize("operation", ["create", "update", "delete"])
def test_failed_commit_keeps_previous_care(
    care_client: TestClient,
    horse_id: str,
    care_types: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """Simuler une panne métier sans perturber les commits de contrôle de session."""
    path = f"/horses/{horse_id}/care-events"
    care = post(care_client, path, care_input(care_types)).json()
    horse = care_client.get(f"/horses/{horse_id}").json()
    detail = f"{path}/{care['id']}"
    commit = Session.commit

    def fail_care_commit(database: Session) -> None:
        """Refuser seulement une transaction qui tente de changer un soin."""
        # Un DELETE direct ne passe pas par Session.deleted. Vérifier la disparition
        # dans cette transaction avant de simuler la panne et le retour arrière.
        deleted = operation == "delete" and database.get(CareEvent, UUID(care["id"])) is None
        if deleted or any(
            isinstance(item, CareEvent)
            for item in (*database.new, *database.identity_map.values(), *database.deleted)
        ):
            raise SQLAlchemyError("détail SQL privé à ne pas exposer")
        commit(database)

    monkeypatch.setattr(Session, "commit", fail_care_commit)
    if operation == "create":
        response = post(care_client, path, care_input(care_types))
    elif operation == "update":
        response = put_care(
            care_client,
            detail,
            care_input(care_types, notes="Changement refusé", revision=care["revision"]),
        )
    else:
        response = delete_revision(care_client, detail, care["revision"])
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "service_unavailable"
    assert "SQL privé" not in response.text
    assert care_client.get(path).json()["items"] == [care]
    assert care_client.get(f"/horses/{horse_id}").json() == horse


def test_invalid_body_and_openapi_use_care_contracts(
    care_client: TestClient, horse_id: str
) -> None:
    """Éviter les erreurs de naissance pour un corps invalide et publier les six routes."""
    path = f"/horses/{horse_id}/care-events"
    response = care_client.post(path, json=[], headers=csrf_headers(care_client))
    assert response.status_code == 422
    assert response.json()["error"]["fields"] == []
    rejected = care_client.post("/care-types", json={})
    assert rejected.status_code == 405 and rejected.headers["Cache-Control"] == "no-store"
    assert rejected.json()["error"]["code"] == "request_rejected"
    schema = care_client.get("/openapi.json").json()
    paths = schema["paths"]
    assert set(paths["/care-types"]) == {"get"}
    assert set(paths["/care-events"]) == {"get"}
    assert set(paths["/horses/{horse_id}/care-events"]) == {"get", "post"}
    assert set(paths["/horses/{horse_id}/care-events/{care_id}"]) == {"get", "put", "delete"}
    assert set(schema["components"]["schemas"]["CareInput"]["required"]) == {
        "care_type_id",
        "care_date",
    }
    assert "price" in schema["components"]["schemas"]["CareInput"]["properties"]
    assert schema["components"]["schemas"]["CareView"]["properties"]["price"]["anyOf"] == [
        {"type": "string"},
        {"type": "null"},
    ]
    assert paths["/horses/{horse_id}/care-events"]["post"]["responses"]["422"]["content"][
        "application/json"
    ]["schema"] == {"$ref": "#/components/schemas/ErrorView"}
