"""Vérifier les pages de chevaux et les choix complets sur des carnets fictifs.

Les totaux filtrés sont comparés au total du carnet et aux options complètes des
sélecteurs. Un second compte vérifie que les compteurs et les choix ne révèlent pas les
fiches privées d'un autre responsable.
"""

from uuid import UUID, uuid5

from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from crin_serein.auth.security import now_utc
from crin_serein.core.config import Settings
from crin_serein.horses.models import Horse
from tests.auth_support import Mailbox, login, register_verified
from tests.test_horses import horse_client as horse_client


def populate_horses(database: Session, owner_id: UUID) -> list[str]:
    """Préparer 55 homonymes pour départager le tri par UUID et dépasser deux pages."""
    now = now_utc()
    identifiers = [uuid5(owner_id, str(index)) for index in range(55)]
    database.add_all(
        [
            Horse(
                id=identifier,
                owner_id=owner_id,
                name="Éclair",
                sex="gelding" if index < 30 else "mare" if index < 54 else None,
                breed="Selle français" if index < 30 else "Connemara",
                notes="Calme, cœur sensible 100%_/" if index < 30 else None,
                created_at=now,
                updated_at=now,
            )
            for index, identifier in enumerate(identifiers)
        ]
    )
    database.commit()
    return sorted(str(identifier) for identifier in identifiers)


def test_horse_pages_and_options(horse_client: TestClient, database_engine: Engine) -> None:
    """Compter tous les résultats avant le découpage et garder les sélecteurs complets."""
    owner_id = UUID(horse_client.get("/auth/me").json()["user"]["id"])
    with Session(database_engine) as database:
        identifiers = populate_horses(database, owner_id)
    pages = [
        horse_client.get("/horses", params={"offset": offset}).json() for offset in (0, 25, 50)
    ]
    assert [len(page["items"]) for page in pages] == [25, 25, 5]
    assert all(page["total"] == page["all_total"] == 55 and page["limit"] == 25 for page in pages)
    assert [item["id"] for page in pages for item in page["items"]] == identifiers
    response = horse_client.get(
        "/horses", params={"q": "ECLAIR FRANCAIS coeur", "sex": "gelding", "offset": 25}
    )
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json()["total"] == 30 and response.json()["all_total"] == 55
    assert len(response.json()["items"]) == 5
    for word in ("%", "_", "/", "ÉCLAIR français CŒUR"):
        assert horse_client.get("/horses", params={"q": word}).json()["total"] == 30
    assert horse_client.get("/horses", params={"sex": "unknown"}).json()["total"] == 1
    assert horse_client.get("/horses", params={"sex": "mare"}).json()["total"] == 24
    assert horse_client.get("/horses", params={"q": "%' OR 1=1"}).json()["total"] == 0
    assert horse_client.get("/horses", params={"offset": 100}).json() == {
        "items": [],
        "total": 55,
        "all_total": 55,
        "offset": 100,
        "limit": 25,
    }
    assert len(horse_client.get("/horses", params={"limit": 100}).json()["items"]) == 55
    options = horse_client.get("/horses/options")
    assert options.status_code == 200 and options.headers["Cache-Control"] == "no-store"
    assert [item["id"] for item in options.json()] == identifiers
    assert all(set(item) == {"id", "name"} for item in options.json())


def test_invalid_horse_page_fields(horse_client: TestClient) -> None:
    """Nommer les filtres ou limites invalides sans recopier la saisie dans les erreurs."""
    for field, value in (
        ("offset", "-1"),
        ("offset", "2147483648"),
        ("limit", "0"),
        ("limit", "101"),
        ("limit", "2.5"),
        ("sex", "invalide"),
        ("q", "x" * 201),
        ("q", "privé\x00"),
    ):
        response = horse_client.get("/horses", params={field: value})
        assert response.status_code == 422
        assert response.json()["error"]["fields"] == [field]
        assert response.headers["Cache-Control"] == "no-store"
        assert "privé" not in response.text


def test_horse_counts_and_options_are_private(
    horse_client: TestClient, database_engine: Engine, mailbox: Mailbox, settings: Settings
) -> None:
    """Ne révéler ni noms ni compteurs d'un autre carnet, même avec ses critères."""
    owner_id = UUID(horse_client.get("/auth/me").json()["user"]["id"])
    with Session(database_engine) as database:
        identifiers = populate_horses(database, owner_id)
    with TestClient(horse_client.app, headers={"Origin": settings.public_web_url}) as other:
        for path in ("/horses", "/horses/options"):
            assert other.get(path).status_code == 401
        register_verified(other, mailbox, "autre@example.com")
        assert login(other, "autre@example.com").status_code == 200
        assert other.get("/horses", params={"q": "ECLAIR", "sex": "gelding"}).json() == {
            "items": [],
            "total": 0,
            "all_total": 0,
            "offset": 0,
            "limit": 25,
        }
        assert other.get("/horses/options").json() == []
        assert other.get(f"/horses/{identifiers[0]}").status_code == 404
