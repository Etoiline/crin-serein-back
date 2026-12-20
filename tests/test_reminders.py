"""Vérifier les rappels avec de vrais comptes HTTP et une base SQLite éphémère.

Les tests contrôlent la persistance, le refus des doublons, les modifications
explicites et la distinction entre une échéance prévue et un soin réalisé.

Les scénarios distinguent une règle héritée de son exception et d'une échéance
ponctuelle. L'état est relu après conflit ou erreur pour s'assurer qu'un ajout refusé
n'a pas remplacé silencieusement le réglage existant.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crin_serein.care.models import CareEvent, CareType
from crin_serein.reminders.models import CareReminder, GeneralCareReminder
from crin_serein.reminders.schemas import FrequencyUnit
from crin_serein.reminders.services import next_care_date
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
def reminder_types(database_engine: Engine) -> dict[str, str]:
    """Préparer deux références fictives et activer les cascades sur la seule base du test."""
    with database_engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    types = {"marechal": uuid4(), "vaccin": uuid4()}
    with Session(database_engine) as database:
        database.add_all(
            [
                CareType(id=identity, code=code, label=code.title())
                for code, identity in types.items()
            ]
        )
        database.commit()
    return {code: str(identity) for code, identity in types.items()}


@pytest.fixture
def reminder_client(
    auth_client: TestClient, mailbox: Mailbox, reminder_types: dict[str, str]
) -> TestClient:
    """Ouvrir un compte vérifié avant de créer les échéances privées."""
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    return auth_client


@pytest.fixture
def reminder_horse(reminder_client: TestClient) -> str:
    """Créer un cheval par son contrat public de carnet."""
    response = post(reminder_client, "/horses", {"name": "Serein"})
    assert response.status_code == 201
    return str(response.json()["id"])


def reminder_input(types: dict[str, str], **changes: Any) -> dict[str, Any]:
    """Fournir une date prévue sans fréquence pour le cas ponctuel."""
    return {"care_type_id": types["marechal"], "due_date": "2099-12-31", **changes}


def test_create_reload_and_frequency(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    database_engine: Engine,
) -> None:
    """Confirmer le commit, relire l'échéance et ne jamais créer de soin réalisé."""
    assert reminder_client.get("/care-reminders").json()["items"] == []
    path = f"/horses/{reminder_horse}/care-reminders"
    response = post(reminder_client, path, reminder_input(reminder_types))
    assert response.status_code == 201
    saved = response.json()
    assert saved["horse_id"] == reminder_horse
    assert saved["frequency_interval"] is saved["frequency_unit"] is None
    assert saved["due_date"] == "2099-12-31"
    assert "owner_id" not in saved
    assert reminder_client.get(response.headers["Location"]).json() == saved
    assert response.headers["Cache-Control"] == "no-store"
    assert reminder_client.get("/care-reminders").json()["items"] == [saved]
    repeated = post(
        reminder_client,
        path,
        reminder_input(
            reminder_types, due_date="2020-01-01", frequency_interval=6, frequency_unit="weeks"
        ),
    )
    assert repeated.status_code == 201
    assert repeated.json()["frequency_interval"] == 6
    assert repeated.json()["frequency_unit"] == "weeks"
    assert reminder_client.get("/care-reminders").json()["items"] == [repeated.json(), saved]
    with Session(database_engine) as database:
        reminder = database.get(CareReminder, UUID(saved["id"]))
        assert reminder is not None and str(reminder.horse_id) == reminder_horse
        assert database.scalar(select(func.count()).select_from(CareEvent)) == 0


def test_combined_filters_and_ownership(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    mailbox: Mailbox,
) -> None:
    """Croiser cheval et type, puis refuser le même carnet depuis un autre compte."""
    client = reminder_client
    other_horse = post(client, "/horses", {"name": "Aurore"}).json()["id"]
    first = post(
        client, f"/horses/{reminder_horse}/care-reminders", reminder_input(reminder_types)
    ).json()
    second = post(
        client,
        f"/horses/{other_horse}/care-reminders",
        reminder_input(
            reminder_types, care_type_id=reminder_types["vaccin"], due_date="2020-01-01"
        ),
    ).json()
    assert client.get("/care-reminders").json()["items"] == [second, first]
    assert client.get("/care-reminders", params={"horse_id": reminder_horse}).json()["items"] == [
        first
    ]
    assert client.get("/care-reminders", params={"care_type_id": reminder_types["vaccin"]}).json()[
        "items"
    ] == [second]
    assert (
        client.get(
            "/care-reminders",
            params={"horse_id": reminder_horse, "care_type_id": reminder_types["vaccin"]},
        ).json()["items"]
        == []
    )
    assert post(client, "/auth/logout", {}).status_code == 204
    register_verified(client, mailbox, "autre@example.com")
    assert login(client, "autre@example.com").status_code == 200
    assert client.get("/care-reminders").json()["items"] == []
    assert client.get("/care-reminders", params={"horse_id": reminder_horse}).status_code == 404
    assert (
        post(
            client, f"/horses/{reminder_horse}/care-reminders", reminder_input(reminder_types)
        ).status_code
        == 404
    )
    for horse_id, identifier in (
        (reminder_horse, first["id"]),
        (other_horse, first["id"]),
        (str(uuid4()), str(uuid4())),
    ):
        rejected = client.get(f"/horses/{horse_id}/care-reminders/{identifier}")
        assert rejected.status_code == 404
        assert rejected.json()["error"]["code"] == "reminder_not_found"
        assert "2099" not in rejected.text


@pytest.mark.parametrize(
    "changes, field",
    [
        ({"due_date": "2026-02-30"}, "due_date"),
        ({"due_date": "2026-01-01T10:00:00Z"}, "due_date"),
        ({"due_date": 12345}, "due_date"),
        ({"due_date": None}, "due_date"),
        ({"due_date": "0000-01-01"}, "due_date"),
        ({"frequency_interval": 0, "frequency_unit": "weeks"}, "frequency_interval"),
        ({"frequency_interval": 1000, "frequency_unit": "months"}, "frequency_interval"),
        ({"frequency_interval": -1, "frequency_unit": "days"}, "frequency_interval"),
        ({"frequency_interval": 1.5, "frequency_unit": "days"}, "frequency_interval"),
        ({"frequency_interval": True, "frequency_unit": "days"}, "frequency_interval"),
        ({"frequency_interval": "6", "frequency_unit": "weeks"}, "frequency_interval"),
        ({"frequency_interval": 6}, "frequency_unit"),
        ({"frequency_unit": "weeks"}, "frequency_unit"),
        ({"frequency_interval": 6, "frequency_unit": "fortnights"}, "frequency_unit"),
        ({"automatic": "true"}, "automatic"),
        ({"automatic": True}, "due_date"),
        ({"automatic": True, "due_date": None}, "frequency_unit"),
        ({"care_type_id": "not-a-uuid"}, "care_type_id"),
    ],
)
def test_invalid_payload_does_not_write(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    database_engine: Engine,
    changes: dict[str, Any],
    field: str,
) -> None:
    """Refuser les dates et fréquences mal formées sans exposer leur saisie ni enregistrer."""
    response = post(
        reminder_client,
        f"/horses/{reminder_horse}/care-reminders",
        reminder_input(reminder_types, **changes),
    )
    assert response.status_code == 422
    assert field in response.json()["error"]["fields"]
    assert "birth_date" not in response.json()["error"]["fields"]
    with Session(database_engine) as database:
        assert database.scalar(select(func.count()).select_from(CareReminder)) == 0


def test_unknown_references_and_extra_fields(
    reminder_client: TestClient, reminder_horse: str, reminder_types: dict[str, str]
) -> None:
    """Valider les références et masquer toute propriété étrangère au contrat."""
    path = f"/horses/{reminder_horse}/care-reminders"
    unknown = post(reminder_client, path, reminder_input(reminder_types, care_type_id=str(uuid4())))
    assert unknown.status_code == 422 and unknown.json()["error"]["fields"] == ["care_type_id"]
    rejected = post(
        reminder_client, path, reminder_input(reminder_types, private_value="PRIVATE_TEST_VALUE")
    )
    assert rejected.status_code == 422 and rejected.json()["error"]["fields"] == []
    assert "PRIVATE_TEST_VALUE" not in rejected.text
    for key in ("horse_id", "care_type_id"):
        response = reminder_client.get("/care-reminders", params={key: "invalid"})
        assert response.status_code == 422 and response.json()["error"]["fields"] == [key]
    assert reminder_client.get(f"/horses/{reminder_horse}/care-reminders/invalid").json()["error"][
        "fields"
    ] == ["reminder_id"]


def test_private_reads_and_csrf_writes(
    reminder_client: TestClient, reminder_horse: str, reminder_types: dict[str, str]
) -> None:
    """Protéger les lectures et refuser les écritures sans preuve CSRF ou avec origine étrangère."""
    client = reminder_client
    path, payload = f"/horses/{reminder_horse}/care-reminders", reminder_input(reminder_types)
    assert client.post(path, json=payload).status_code == 403
    headers = csrf_headers(client)
    assert (
        client.post(
            path, json=payload, headers={**headers, "Origin": "https://autre.example.com"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            path, content="un texte", headers={**headers, "Content-Type": "text/plain"}
        ).status_code
        == 415
    )
    assert post(client, "/auth/logout", {}).status_code == 204
    for route in ("/care-reminders", f"{path}/{uuid4()}"):
        response = client.get(route)
        assert response.status_code == 401 and response.headers["Cache-Control"] == "no-store"


def test_commit_failure_remains_private(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    database_engine: Engine,
) -> None:
    """Ne confirmer aucun rappel quand le commit échoue et ne jamais retourner de détail SQL."""
    original = Session.commit
    horse_path = f"/horses/{reminder_horse}"
    horse = reminder_client.get(horse_path).json()

    def fail_reminder_commit(database: Session) -> None:
        # INSERT RETURNING a déjà chargé le rappel dans la session. Provoquer
        # la panne après son insertion et avant la validation des deux écritures.
        if any(isinstance(item, CareReminder) for item in database.identity_map.values()):
            raise SQLAlchemyError("PRIVATE_SQL_TEST_VALUE")
        original(database)

    monkeypatch.setattr(Session, "commit", fail_reminder_commit)
    response = post(
        reminder_client, f"/horses/{reminder_horse}/care-reminders", reminder_input(reminder_types)
    )
    assert response.status_code == 503 and "PRIVATE_SQL_TEST_VALUE" not in response.text
    assert reminder_client.get(horse_path).json() == horse
    with Session(database_engine) as database:
        assert database.scalar(select(func.count()).select_from(CareReminder)) == 0


def test_horse_deletion_cascades_reminders(
    reminder_client: TestClient, reminder_horse: str, reminder_types: dict[str, str]
) -> None:
    """Retirer les échéances du cheval supprimé tout en gardant celles de l'autre."""
    client = reminder_client
    kept_horse = post(client, "/horses", {"name": "Aurore"}).json()["id"]
    horse_path = f"/horses/{reminder_horse}"
    original = client.get(horse_path).json()
    added = post(client, f"{horse_path}/care-reminders", reminder_input(reminder_types))
    assert added.status_code == 201
    assert delete_revision(client, horse_path, original["revision"]).status_code == 409
    assert client.get(added.headers["Location"]).json() == added.json()
    horse = client.get(horse_path).json()
    # Un ajout sur un autre cheval ne doit pas périmer la confirmation relue.
    kept = post(
        client, f"/horses/{kept_horse}/care-reminders", reminder_input(reminder_types)
    ).json()
    response = delete_revision(client, horse_path, horse["revision"])
    assert response.status_code == 204
    assert client.get("/care-reminders").json()["items"] == [kept]


def automatic_input(types: dict[str, str], **changes: Any) -> dict[str, Any]:
    """Configurer l'exemple demandé : un an calendaire après le dernier vaccin."""
    return {
        "care_type_id": types["vaccin"],
        "automatic": True,
        "frequency_interval": 1,
        "frequency_unit": "years",
        **changes,
    }


@pytest.mark.parametrize(
    "previous, interval, unit, expected",
    [
        ("2024-02-29", 1, "years", "2025-02-28"),
        ("2024-02-29", 4, "years", "2028-02-29"),
        ("2023-01-31", 1, "months", "2023-02-28"),
        ("2024-01-31", 1, "months", "2024-02-29"),
        ("2024-08-31", 6, "months", "2025-02-28"),
        ("2024-12-30", 2, "days", "2025-01-01"),
        ("2024-12-30", 1, "weeks", "2025-01-06"),
    ],
)
def test_calendar_reminder(
    previous: str, interval: int, unit: FrequencyUnit, expected: str
) -> None:
    """Respecter les années civiles, fins de mois et changements d'année sans décalage horaire."""
    assert next_care_date(date.fromisoformat(previous), interval, unit).isoformat() == expected


def test_automatic_rule_tracks_care_changes(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    database_engine: Engine,
) -> None:
    """Suivre la date réelle, les corrections et suppressions sans dupliquer la règle."""
    client = reminder_client
    path = f"/horses/{reminder_horse}/care-reminders"
    created = post(client, path, automatic_input(reminder_types))
    assert created.status_code == 201
    reminder_id = created.json()["id"]
    assert created.json()["due_date"] is created.json()["last_care_date"] is None
    care_path = f"/horses/{reminder_horse}/care-events"
    first = post(
        client, care_path, {"care_type_id": reminder_types["vaccin"], "care_date": "2024-02-29"}
    )
    assert first.status_code == 201
    detail = created.headers["Location"]
    assert client.get(detail).json()["due_date"] == "2025-02-28"
    newer = post(
        client, care_path, {"care_type_id": reminder_types["vaccin"], "care_date": "2025-06-12"}
    ).json()
    # Saisir ensuite une intervention plus ancienne ne déplace pas l'échéance.
    post(client, care_path, {"care_type_id": reminder_types["vaccin"], "care_date": "2023-01-01"})
    another_horse = post(client, "/horses", {"name": "Aurore"}).json()["id"]
    post(
        client,
        f"/horses/{another_horse}/care-events",
        {"care_type_id": reminder_types["vaccin"], "care_date": "2026-01-01"},
    )
    post(client, care_path, {"care_type_id": reminder_types["marechal"], "care_date": "2026-01-01"})
    view = client.get("/care-reminders").json()["items"][0]
    assert view["id"] == reminder_id and view["last_care_date"] == "2025-06-12"
    assert view["due_date"] == "2026-06-12"
    updated = client.put(
        f"{care_path}/{newer['id']}",
        json={
            "care_type_id": reminder_types["vaccin"],
            "care_date": "2025-05-02",
            "revision": newer["revision"],
        },
        headers=csrf_headers(client),
    )
    assert updated.status_code == 200 and client.get(detail).json()["due_date"] == "2026-05-02"
    changed = client.put(
        f"{care_path}/{newer['id']}",
        json={
            "care_type_id": reminder_types["marechal"],
            "care_date": "2025-05-02",
            "revision": updated.json()["revision"],
        },
        headers=csrf_headers(client),
    )
    assert changed.status_code == 200 and client.get(detail).json()["due_date"] == "2025-02-28"
    assert client.get(detail).json()["revision"] == created.json()["revision"]
    for record in client.get(
        "/care-events",
        params={"horse_id": reminder_horse, "care_type_id": reminder_types["vaccin"]},
    ).json()["items"]:
        assert (
            delete_revision(client, f"{care_path}/{record['id']}", record["revision"]).status_code
            == 204
        )
    assert client.get(detail).json()["due_date"] is None
    assert client.get(detail).json()["last_care_date"] is None
    with Session(database_engine) as database:
        rule = database.get(CareReminder, UUID(reminder_id))
        assert rule is not None and rule.due_date is None and rule.automatic
        assert database.scalar(select(func.count()).select_from(CareReminder)) == 1


def test_preview_configure_and_disable_rule(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    database_engine: Engine,
) -> None:
    """Prévisualiser sans écrire, modifier la fréquence et désactiver sans toucher au soin."""
    client = reminder_client
    path = f"/horses/{reminder_horse}/care-reminders"
    params: dict[str, str | int] = {
        "care_type_id": reminder_types["vaccin"],
        "frequency_interval": 1,
        "frequency_unit": "years",
    }
    assert client.get(f"{path}/preview", params=params).json() == {
        "last_care_date": None,
        "due_date": None,
        "calculation_error": None,
    }
    with Session(database_engine) as database:
        assert database.scalar(select(func.count()).select_from(CareReminder)) == 0
    post(
        client,
        f"/horses/{reminder_horse}/care-events",
        {"care_type_id": reminder_types["vaccin"], "care_date": "2024-01-31"},
    )
    assert (
        client.get(f"{path}/preview", params={**params, "frequency_unit": "months"}).json()[
            "due_date"
        ]
        == "2024-02-29"
    )
    auto = post(client, path, automatic_input(reminder_types))
    detail = auto.headers["Location"]
    horse = client.get(f"/horses/{reminder_horse}").json()
    duplicate = post(client, path, automatic_input(reminder_types, frequency_interval=2))
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "reminder_already_configured"
    assert client.get(f"/horses/{reminder_horse}").json() == horse
    assert client.get(detail).json() == auto.json()
    updated = client.put(
        detail,
        json=automatic_input(
            reminder_types,
            frequency_interval=6,
            frequency_unit="months",
            revision=auto.json()["revision"],
        ),
        headers=csrf_headers(client),
    )
    assert updated.status_code == 200 and updated.json()["due_date"] == "2024-07-31"
    assert updated.json()["id"] == auto.json()["id"]
    assert updated.json()["created_at"] == auto.json()["created_at"]
    assert delete_revision(client, detail, updated.json()["revision"]).status_code == 204
    assert (
        client.get(detail).status_code == 404
        and client.get("/care-reminders").json()["items"] == []
    )
    with Session(database_engine) as database:
        assert database.scalar(select(func.count()).select_from(CareEvent)) == 1


def test_manual_reminder_and_rule_conversion(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
) -> None:
    """Conserver les dates choisies et changer de mode sans écraser une autre règle."""
    client = reminder_client
    path = f"/horses/{reminder_horse}/care-reminders"
    auto = post(client, path, automatic_input(reminder_types))
    manual = post(
        client, path, reminder_input(reminder_types, frequency_interval=1, frequency_unit="years")
    )
    detail = manual.headers["Location"]
    post(
        client,
        f"/horses/{reminder_horse}/care-events",
        {"care_type_id": reminder_types["marechal"], "care_date": "2024-01-01"},
    )
    assert client.get(detail).json()["due_date"] == "2099-12-31"
    assert (
        client.put(
            detail,
            json=automatic_input(reminder_types, revision=manual.json()["revision"]),
            headers=csrf_headers(client),
        ).status_code
        == 409
    )
    assert client.get(detail).json()["care_type_id"] == reminder_types["marechal"]
    converted = client.put(
        detail,
        json=automatic_input(
            reminder_types,
            care_type_id=reminder_types["marechal"],
            revision=manual.json()["revision"],
        ),
        headers=csrf_headers(client),
    )
    assert converted.status_code == 200 and converted.json()["due_date"] == "2025-01-01"
    manual_again = client.put(
        auto.headers["Location"],
        json=reminder_input(reminder_types, revision=auto.json()["revision"]),
        headers=csrf_headers(client),
    )
    assert manual_again.status_code == 200 and not manual_again.json()["automatic"]
    assert post(client, path, automatic_input(reminder_types)).status_code == 201


def test_preview_and_configuration_private_access(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    mailbox: Mailbox,
) -> None:
    """Protéger l'aperçu, les changements et la désactivation contre un autre compte."""
    client = reminder_client
    path = f"/horses/{reminder_horse}/care-reminders"
    created = post(client, path, automatic_input(reminder_types))
    detail = created.headers["Location"]
    payload = automatic_input(reminder_types, revision=created.json()["revision"])
    assert client.put(detail, json=payload).status_code == 403
    assert client.delete(detail, headers={"Content-Type": "application/json"}).status_code == 403
    post(client, "/auth/logout", {})
    params: dict[str, str | int] = {
        "care_type_id": reminder_types["vaccin"],
        "frequency_interval": 1,
        "frequency_unit": "years",
    }
    assert client.get(f"{path}/preview", params=params).status_code == 401
    register_verified(client, mailbox, "autre@example.com")
    login(client, "autre@example.com")
    assert client.get(f"{path}/preview", params=params).status_code == 404
    assert client.put(detail, json=payload, headers=csrf_headers(client)).status_code == 404
    assert delete_revision(client, detail, created.json()["revision"]).status_code == 404


def test_calendar_overflow_stays_explicit(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
) -> None:
    """Éviter une erreur serveur ou une fausse attente lorsqu'une durée dépasse l'an 9999."""
    client = reminder_client
    post(
        client,
        f"/horses/{reminder_horse}/care-events",
        {"care_type_id": reminder_types["vaccin"], "care_date": "2024-01-01"},
    )
    # La borne 999 limite les années en HTTP ; les jours près de la borne sont
    # vérifiés directement car les soins futurs sont refusés par le contrat métier.
    with pytest.raises(OverflowError):
        next_care_date(date(9999, 12, 31), 1, "days")
    with pytest.raises(OverflowError):
        next_care_date(date(9999, 12, 31), 1, "years")
    preview = client.get(
        f"/horses/{reminder_horse}/care-reminders/preview",
        params={
            "care_type_id": reminder_types["vaccin"],
            "frequency_interval": 0,
            "frequency_unit": "years",
        },
    )
    assert preview.status_code == 422 and preview.json()["error"]["fields"] == [
        "frequency_interval"
    ]


def all_reminders_input(types: dict[str, str], **changes: Any) -> dict[str, Any]:
    """Définir une durée commune, sans accepter de cheval ou de date dans le corps."""
    return {
        "care_type_id": types["vaccin"],
        "frequency_interval": 1,
        "frequency_unit": "years",
        **changes,
    }


@pytest.mark.parametrize("general", [False, True], ids=["individual", "general"])
def test_stale_reminder_update_preserves_the_saved_change(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    general: bool,
) -> None:
    """Exiger la révision du réglage et la propager aux échéances héritées."""
    client = reminder_client
    if general:
        payload = all_reminders_input(reminder_types)
        created = post(client, "/care-reminders/automatic", payload).json()
        initial = created["rule"]
        assert created["reminders"][0]["revision"] == initial["revision"]
        detail = f"/care-reminders/general/{initial['id']}"
        read_path = "/care-reminders/general"
    else:
        payload = automatic_input(reminder_types)
        created = post(client, f"/horses/{reminder_horse}/care-reminders", payload)
        initial = created.json()
        detail = read_path = created.headers["Location"]
    headers = csrf_headers(client)
    for data in (payload, payload | {"revision": "invalide"}):
        invalid = client.put(detail, json=data, headers=headers)
        assert invalid.status_code == 422 and invalid.json()["error"]["fields"] == ["revision"]

    saved = client.put(
        detail,
        json=payload | {"revision": initial["revision"], "frequency_interval": 2},
        headers=headers,
    )
    assert saved.status_code == 200
    current = saved.json()["rule"] if general else saved.json()
    assert current["revision"] != initial["revision"] and current["frequency_interval"] == 2
    stale = client.put(
        detail,
        json=payload | {"revision": initial["revision"], "frequency_interval": 3},
        headers=headers,
    )
    assert (
        stale.status_code == 409 and stale.json()["error"]["code"] == "reminder_revision_conflict"
    )
    # La confirmation ouverte avant le changement ne doit ni désactiver la règle
    # commune ni faire disparaître un réglage individuel devenu plus récent.
    assert_protected_delete(client, detail, initial["revision"], "reminder_revision_conflict")
    assert client.get(read_path).json() == ([current] if general else current)
    effective = client.get("/care-reminders").json()["items"][0]
    assert effective["revision"] == current["revision"] and effective["frequency_interval"] == 2
    if general:
        assert saved.json()["reminders"] == [effective]


def test_all_horses_preview_creation_and_explicit_update_are_owner_scoped(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    mailbox: Mailbox,
) -> None:
    """Calculer les dates par cheval et conserver les rappels ponctuels et étrangers."""
    client = reminder_client
    second = post(client, "/horses", {"name": "Aurore"}).json()["id"]
    post(
        client,
        f"/horses/{reminder_horse}/care-events",
        {"care_type_id": reminder_types["vaccin"], "care_date": "2024-02-29"},
    )
    first_rule = post(
        client, f"/horses/{reminder_horse}/care-reminders", automatic_input(reminder_types)
    ).json()
    manual = post(
        client,
        f"/horses/{reminder_horse}/care-reminders",
        reminder_input(reminder_types, care_type_id=reminder_types["vaccin"]),
    ).json()
    post(client, "/auth/logout", {})
    register_verified(client, mailbox, "other-all@example.com")
    login(client, "other-all@example.com")
    foreign = post(client, "/horses", {"name": "Cheval privé"}).json()["id"]
    foreign_rule = post(
        client,
        f"/horses/{foreign}/care-reminders",
        automatic_input(reminder_types, frequency_unit="days"),
    ).json()
    post(client, "/auth/logout", {})
    login(client)
    payload = all_reminders_input(reminder_types, frequency_interval=6, frequency_unit="months")
    preview = client.get("/care-reminders/preview", params=payload)
    assert preview.status_code == 200 and preview.headers["Cache-Control"] == "no-store"
    previews = {item["horse_id"]: item for item in preview.json()}
    assert set(previews) == {reminder_horse, second}
    assert previews[reminder_horse]["due_date"] == "2025-02-28"
    assert previews[reminder_horse]["source"] == "specific"
    assert previews[second]["due_date"] is previews[second]["last_care_date"] is None
    assert "Cheval privé" not in preview.text
    configured = post(client, "/care-reminders/automatic", payload)
    assert configured.status_code == 200 and configured.headers["Cache-Control"] == "no-store"
    records = {item["horse_id"]: item for item in configured.json()["reminders"]}
    general = configured.json()["rule"]
    assert general["frequency_interval"] == 6
    assert set(records) == {reminder_horse, second}
    assert records[reminder_horse]["id"] == first_rule["id"]
    assert records[reminder_horse]["created_at"] == first_rule["created_at"]
    assert records[reminder_horse]["due_date"] == "2025-02-28"
    assert records[reminder_horse]["source"] == "specific"
    assert records[second]["source"] == "general" and records[second]["frequency_interval"] == 6
    assert all(item["general_reminder_id"] == general["id"] for item in records.values())
    assert client.get(f"/horses/{reminder_horse}/care-reminders/{manual['id']}").json() == manual
    snapshot = client.get("/care-reminders").json()["items"]
    for duplicate_payload in (payload, {**payload, "frequency_interval": 2}):
        rejected = post(client, "/care-reminders/automatic", duplicate_payload)
        assert rejected.status_code == 409
        assert rejected.json()["error"]["code"] == "general_reminder_already_configured"
        assert client.get("/care-reminders/general").json() == [general]
        assert client.get("/care-reminders").json()["items"] == snapshot
    updated = client.put(
        f"/care-reminders/general/{general['id']}",
        json={**payload, "frequency_interval": 2, "revision": general["revision"]},
        headers=csrf_headers(client),
    )
    assert updated.status_code == 200 and updated.headers["Cache-Control"] == "no-store"
    assert updated.json()["rule"]["id"] == general["id"]
    assert updated.json()["rule"]["created_at"] == general["created_at"]
    assert updated.json()["rule"]["frequency_interval"] == 2
    changed = {item["horse_id"]: item for item in updated.json()["reminders"]}
    assert changed[reminder_horse] == records[reminder_horse]
    assert changed[second]["frequency_interval"] == 2
    post(client, "/auth/logout", {})
    login(client, "other-all@example.com")
    assert client.get("/care-reminders").json()["items"] == [foreign_rule]


def test_all_horses_commit_failure_is_atomic(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    database_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ne conserver aucun changement si le commit du réglage groupé échoue."""
    client = reminder_client
    post(client, "/horses", {"name": "Aurore"})
    original_rule = post(
        client, f"/horses/{reminder_horse}/care-reminders", automatic_input(reminder_types)
    ).json()
    original_commit = Session.commit

    def fail_batch(database: Session) -> None:
        # La réponse est construite sous verrou à partir du réglage déjà inséré.
        if any(isinstance(item, GeneralCareReminder) for item in database.identity_map.values()):
            raise SQLAlchemyError("PRIVATE_BATCH_FAILURE")
        original_commit(database)

    monkeypatch.setattr(Session, "commit", fail_batch)
    rejected = post(
        client,
        "/care-reminders/automatic",
        all_reminders_input(reminder_types, frequency_interval=6, frequency_unit="months"),
    )
    assert rejected.status_code == 503 and "PRIVATE_BATCH_FAILURE" not in rejected.text
    assert client.get("/care-reminders").json()["items"] == [original_rule]
    with Session(database_engine) as database:
        assert database.scalar(select(func.count()).select_from(CareReminder)) == 1
        assert database.scalar(select(func.count()).select_from(GeneralCareReminder)) == 0


def test_specific_overrides_general_and_deletion_restores_current_rule(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
) -> None:
    """Une exception masque la règle commune ; sa suppression retrouve le réglage actuel."""
    client = reminder_client
    care = post(
        client,
        f"/horses/{reminder_horse}/care-events",
        {
            "care_type_id": reminder_types["vaccin"],
            "care_date": "2024-02-29",
        },
    )
    assert care.status_code == 201
    first = post(client, "/care-reminders/automatic", all_reminders_input(reminder_types)).json()
    assert first["reminders"][0]["source"] == "general"
    specific = post(
        client,
        f"/horses/{reminder_horse}/care-reminders",
        automatic_input(
            reminder_types,
            frequency_interval=6,
            frequency_unit="months",
        ),
    )
    assert specific.status_code == 201
    assert specific.json()["general_reminder_id"] == first["rule"]["id"]
    assert specific.json()["due_date"] == "2024-08-29"
    assert client.get("/care-reminders").json()["items"] == [specific.json()]
    changed_response = client.put(
        f"/care-reminders/general/{first['rule']['id']}",
        json=all_reminders_input(
            reminder_types,
            frequency_interval=2,
            revision=first["rule"]["revision"],
        ),
        headers=csrf_headers(client),
    )
    assert changed_response.status_code == 200
    changed = changed_response.json()
    assert changed["rule"]["id"] == first["rule"]["id"]
    assert changed["reminders"] == [specific.json()]
    future = post(client, "/horses", {"name": "Cheval ajouté ensuite"}).json()["id"]
    inherited = client.get("/care-reminders", params={"horse_id": future}).json()["items"]
    assert len(inherited) == 1 and inherited[0]["source"] == "general"
    assert inherited[0]["frequency_interval"] == 2 and inherited[0]["due_date"] is None
    deleted = delete_revision(client, specific.headers["Location"], specific.json()["revision"])
    assert deleted.status_code == 204
    restored = client.get("/care-reminders", params={"horse_id": reminder_horse}).json()["items"]
    assert len(restored) == 1 and restored[0]["source"] == "general"
    assert restored[0]["due_date"] == "2026-02-28" and restored[0]["frequency_interval"] == 2
    assert client.get("/care-reminders/general").json() == [changed["rule"]]
    assert (
        client.get(f"/horses/{reminder_horse}/care-events").json()["items"][0]["id"]
        == care.json()["id"]
    )


def test_general_deletion_and_foreign_access_leave_exceptions_and_manual_dates(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    mailbox: Mailbox,
) -> None:
    """Protéger les réglages communs par responsable et conserver les autres rappels."""
    client = reminder_client
    general = post(client, "/care-reminders/automatic", all_reminders_input(reminder_types)).json()[
        "rule"
    ]
    specific = post(
        client, f"/horses/{reminder_horse}/care-reminders", automatic_input(reminder_types)
    ).json()
    manual = post(
        client, f"/horses/{reminder_horse}/care-reminders", reminder_input(reminder_types)
    ).json()
    path = f"/care-reminders/general/{general['id']}"
    assert client.delete(path, headers={"Content-Type": "application/json"}).status_code == 403
    payload = all_reminders_input(
        reminder_types, frequency_interval=2, revision=general["revision"]
    )
    assert client.put(path, json=payload).status_code == 403
    post(client, "/auth/logout", {})
    register_verified(client, mailbox, "general-other@example.com")
    login(client, "general-other@example.com")
    assert client.get("/care-reminders/general").json() == []
    assert client.put(path, json=payload, headers=csrf_headers(client)).status_code == 404
    assert (
        client.put(
            f"/care-reminders/general/{uuid4()}", json=payload, headers=csrf_headers(client)
        ).status_code
        == 404
    )
    assert delete_revision(client, path, general["revision"]).status_code == 404
    missing = f"/care-reminders/general/{uuid4()}"
    assert delete_revision(client, missing, general["revision"]).status_code == 404
    post(client, "/auth/logout", {})
    login(client)
    assert delete_revision(client, path, general["revision"]).status_code == 204
    records = client.get("/care-reminders").json()["items"]
    assert len(records) == 2
    specific["general_reminder_id"] = None
    assert specific in records and manual in records
    assert client.get("/care-reminders/general").json() == []


def test_general_update_validation_and_commit_failure_preserve_the_rule(
    reminder_client: TestClient,
    reminder_horse: str,
    reminder_types: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Une correction invalide ou non confirmée ne doit changer ni la règle ni les échéances."""
    client = reminder_client
    payload = all_reminders_input(reminder_types)
    original = post(client, "/care-reminders/automatic", payload).json()
    path = f"/care-reminders/general/{original['rule']['id']}"
    payload["revision"] = original["rule"]["revision"]
    rejected = client.put(
        path,
        json={**payload, "care_type_id": reminder_types["marechal"]},
        headers=csrf_headers(client),
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["fields"] == ["care_type_id"]
    invalid = client.put(
        path, json={**payload, "frequency_interval": 0}, headers=csrf_headers(client)
    )
    assert invalid.status_code == 422
    original_commit = Session.commit

    def fail_update(database: Session) -> None:
        if any(isinstance(item, GeneralCareReminder) for item in database.identity_map.values()):
            raise SQLAlchemyError("PRIVATE_UPDATE_FAILURE")
        original_commit(database)

    monkeypatch.setattr(Session, "commit", fail_update)
    failed = client.put(
        path, json={**payload, "frequency_interval": 2}, headers=csrf_headers(client)
    )
    assert failed.status_code == 503 and "PRIVATE_UPDATE_FAILURE" not in failed.text
    assert client.get("/care-reminders/general").json() == [original["rule"]]
    assert client.get("/care-reminders").json()["items"] == original["reminders"]
    post(client, "/auth/logout", {})
    assert client.put(path, json=payload, headers=csrf_headers(client)).status_code == 401


@pytest.mark.parametrize(
    "changes",
    [
        {"frequency_interval": 0},
        {"frequency_interval": 1.5},
        {"frequency_interval": True},
        {"frequency_interval": "1"},
        {"frequency_unit": "unknown"},
        {"due_date": "2026-01-01"},
        {"horse_id": "PRIVATE_EXTRA_VALUE"},
    ],
)
def test_all_horses_reject_invalid_settings(
    reminder_client: TestClient,
    reminder_types: dict[str, str],
    reminder_horse: str,
    changes: dict[str, Any],
) -> None:
    """Valider tout le réglage avant écriture et masquer un champ étranger."""
    response = post(
        reminder_client, "/care-reminders/automatic", all_reminders_input(reminder_types, **changes)
    )
    assert response.status_code == 422 and "PRIVATE_EXTRA_VALUE" not in response.text
    assert "birth_date" not in response.json()["error"]["fields"]
    assert reminder_client.get("/care-reminders").json()["items"] == []


def test_all_horses_require_account_csrf_and_current_horses(
    reminder_client: TestClient,
    reminder_types: dict[str, str],
) -> None:
    """Protéger le réglage groupé et refuser une sélection sans cheval actuel."""
    client = reminder_client
    payload = all_reminders_input(reminder_types)
    assert client.post("/care-reminders/automatic", json=payload).status_code == 403
    assert post(client, "/care-reminders/automatic", payload).status_code == 422
    assert client.get("/care-reminders/preview", params=payload).json() == []
    post(client, "/auth/logout", {})
    assert client.get("/care-reminders/preview", params=payload).status_code == 401
    assert post(client, "/care-reminders/automatic", payload).status_code == 401
