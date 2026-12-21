"""Vérifier les photos privées, leur validation et leur transaction avec la fiche.

Les cas couvrent conservation, remplacement et retrait, puis une erreur de commit qui
doit préserver l'image précédente. Les essais de concurrence vérifient le budget de
conversion et sa récupération après un contenu invalide. Les mesures SQL distinguent
le coût de la requête privée et les colonnes réellement demandées pour chaque vue.
"""

import asyncio
import base64
import io
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any, cast
from uuid import UUID, uuid4
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import Connection, Engine, event, inspect, select
from sqlalchemy.engine import ExecutionContext
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.horses import photos as photo_processing
from crin_serein.horses.models import Horse
from crin_serein.horses.photos import add_photos_to_export
from tests.auth_support import (
    Mailbox,
    csrf_headers,
    delete_revision,
    login,
    post,
    register_verified,
)
from tests.test_horses import put
from tests.test_private_read_queries import sql_operations


@pytest.fixture
def horse_client(auth_client: TestClient, mailbox: Mailbox) -> TestClient:
    """Exercer les photos avec une véritable session de compte vérifié."""
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    return auth_client


def photo(format: str = "PNG", size: tuple[int, int] = (1200, 800)) -> str:
    """Produire un fichier fictif avec un EXIF qui ne doit jamais être restitué."""
    image = Image.new("RGB", size, "#315949")
    metadata = Image.Exif()
    metadata[270] = "description privée à retirer"
    metadata[274] = 6
    output = io.BytesIO()
    image.save(output, format=format, exif=metadata)
    mime = {"PNG": "png", "JPEG": "jpeg", "WEBP": "webp"}[format]
    return f"data:image/{mime};base64," + base64.b64encode(output.getvalue()).decode()


@pytest.mark.parametrize("format", ["PNG", "JPEG", "WEBP"])
def test_photo_is_private_normalized_and_deferred(
    horse_client: TestClient, database_engine: Engine, format: str
) -> None:
    """Sauvegarder les pixels sans gonfler les listes, conserver l'orientation et retirer l'EXIF."""
    created = post(horse_client, "/horses", {"name": "Serein", "photo": photo(format)})
    assert created.status_code == 201
    horse = created.json()
    assert "photo" not in horse and "photo_data" not in horse
    assert horse["photo_url"].startswith(f"/horses/{horse['id']}/photo?v=")
    result = horse_client.get(horse["photo_url"])
    assert result.status_code == 200
    assert result.headers["Content-Type"] == "image/webp"
    assert result.headers["Cache-Control"] == "no-store"
    assert result.headers["X-Content-Type-Options"] == "nosniff"
    with Image.open(io.BytesIO(result.content)) as image:
        assert image.size == (640, 960)
        assert not image.getexif()
    assert horse_client.get("/horses").json()["items"] == [horse]
    assert horse_client.get("/horses/options").json() == [{"id": horse["id"], "name": "Serein"}]
    with Session(database_engine) as database:
        saved = database.get(Horse, UUID(horse["id"]))
        assert saved is not None and "photo_data" in inspect(saved).unloaded
    # La fin de session interdit aussi l'URL directe d'une image déjà connue.
    assert post(horse_client, "/auth/logout", {}).status_code == 204
    assert horse_client.get(horse["photo_url"]).status_code == 401


@pytest.mark.parametrize("with_photo", [True, False])
def test_photo_sql_budget(
    horse_client: TestClient, database_engine: Engine, with_photo: bool
) -> None:
    """Limiter le GET à une lecture métier, y compris pour une fiche sans photo."""
    data = {"name": "Serein", "photo": photo(size=(48, 32)) if with_photo else None}
    horse = post(horse_client, "/horses", data).json()
    url = horse["photo_url"] or f"/horses/{horse['id']}/photo"

    # La connexion et la création sont hors mesure. Les contrôles de session,
    # l'écriture d'activité et les CGU restent dans le budget de la requête HTTP.
    with sql_operations(database_engine) as operations:
        response = horse_client.get(url)

    assert response.status_code == (200 if with_photo else 404)
    if not with_photo:
        assert response.json()["error"]["message"] == "Aucune photo disponible pour ce cheval."
    assert operations.count("UPDATE") == 1
    assert len(operations) <= 4, operations


def test_only_photo_route_selects_pixels(horse_client: TestClient, database_engine: Engine) -> None:
    """Écarter les octets des lectures JSON et les colonnes de fiche du téléchargement."""
    horse = post(horse_client, "/horses", {"name": "Serein", "photo": photo(size=(48, 32))}).json()
    projections: list[tuple[str, ...]] = []

    def observe(
        connection: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        """Repérer aussi une sous-requête de comptage qui inclurait la photo."""
        # Seuls les noms de colonnes sont conservés, sans paramètres ni contenu privé.
        if "photo_data" in statement.lower():
            projections.append(tuple(column[0] for column in cursor.description))

    event.listen(database_engine, "after_cursor_execute", observe)
    try:
        # Un filtre active les deux compteurs, avant et après recherche.
        assert horse_client.get("/horses", params={"q": "Serein"}).json()["items"] == [horse]
        assert horse_client.get(f"/horses/{horse['id']}").json() == horse
        assert horse_client.get("/horses/options").status_code == 200
        assert projections == []
        assert horse_client.get(horse["photo_url"]).status_code == 200
        assert projections == [("photo_data",)]
    finally:
        event.remove(database_engine, "after_cursor_execute", observe)


def test_photo_is_preserved_replaced_removed_and_deleted(horse_client: TestClient) -> None:
    """Ne changer la photo que sur demande explicite, dans la même écriture que le nom."""
    horse = post(horse_client, "/horses", {"name": "Serein", "photo": photo()}).json()
    original = horse_client.get(horse["photo_url"]).content
    preserved = put(horse_client, horse, {"name": "Serein du pré"}).json()
    assert preserved["photo_url"] == horse["photo_url"]
    assert horse_client.get(preserved["photo_url"]).content == original
    replaced = put(horse_client, preserved, {"name": "Serein", "photo": photo("JPEG", (100, 50))})
    assert replaced.status_code == 200
    updated = replaced.json()
    assert updated["photo_url"] != preserved["photo_url"]
    # Un ancien brouillon ne peut pas retirer une image qui vient d'être remplacée.
    refused = put(horse_client, preserved, {"name": "Serein", "photo": None})
    assert refused.status_code == 409
    assert horse_client.get(updated["photo_url"]).status_code == 200
    removed = put(horse_client, updated, {"name": "Serein", "photo": None}).json()
    assert removed["photo_url"] is None
    assert horse_client.get(updated["photo_url"]).status_code == 404
    restored = put(horse_client, removed, {"name": "Serein", "photo": photo()}).json()
    # La réintroduction d'une photo invalide aussi les confirmations de suppression antérieures.
    path = f"/horses/{horse['id']}"
    assert delete_revision(horse_client, path, removed["revision"]).status_code == 409
    assert horse_client.get(restored["photo_url"]).status_code == 200
    result = delete_revision(horse_client, path, restored["revision"])
    assert result.status_code == 204
    assert horse_client.get(restored["photo_url"]).status_code == 404


@pytest.mark.parametrize(
    "value",
    [
        "",
        "https://example.com/photo.jpg",
        "data:image/svg+xml;base64,PHN2Zy8+",
        "data:image/jpeg;base64,cHJpdmU=",
        "data:image/png;base64,@@@",
        "data:image/png;base64," + "A" * (4 * ((5 * 1024 * 1024 + 2) // 3) + 4),
        {"content": "photo"},
    ],
    ids=["empty", "remote", "svg", "fake", "base64", "oversized", "object"],
)
def test_invalid_photo_never_changes_the_horse(horse_client: TestClient, value: object) -> None:
    """Une photo refusée garde à la fois le nom et l'image précédents, sans fuite de saisie."""
    horse = post(horse_client, "/horses", {"name": "Serein", "photo": photo()}).json()
    response = put(horse_client, horse, {"name": "Refusé", "photo": value})
    assert response.status_code == 422
    assert response.json()["error"]["fields"] == ["photo"]
    assert horse_client.get(f"/horses/{horse['id']}").json() == horse


def test_photo_dimensions_and_content_type_are_checked(horse_client: TestClient) -> None:
    """Limiter les pixels avant décodage et contrôler le format réel plutôt que son préfixe."""
    huge = photo(size=(5000, 4001))
    mismatch = photo().replace("image/png", "image/jpeg", 1)
    for value in (huge, mismatch):
        result = post(horse_client, "/horses", {"name": "Refusé", "photo": value})
        assert result.status_code == 422
    assert horse_client.get("/horses").json()["items"] == []


def test_photo_respects_owner_and_csrf(horse_client: TestClient, mailbox: Mailbox) -> None:
    """Refuser les photos d'autrui comme les images absentes, même avec leur URL complète."""
    horse = post(horse_client, "/horses", {"name": "Serein", "photo": photo()}).json()
    denied = horse_client.put(f"/horses/{horse['id']}", json={"name": "Refusé", "photo": None})
    assert denied.status_code == 403
    assert horse_client.get(f"/horses/{horse['id']}").json() == horse
    post(horse_client, "/auth/logout", {})
    register_verified(horse_client, mailbox, email="other@example.com")
    assert login(horse_client, email="other@example.com").status_code == 200
    # Même avec le bon identifiant de version, le second compte ne peut pas
    # distinguer le cheval du premier compte d'une fiche qui n'existe pas.
    foreign = horse_client.get(horse["photo_url"])
    unknown = horse_client.get(f"/horses/{uuid4()}/photo")
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json()["error"] == unknown.json()["error"]
    assert put(horse_client, horse, {"name": "Refusé", "photo": photo()}).status_code == 404
    absent = post(horse_client, "/horses", {"name": "Sans photo"}).json()
    assert absent["photo_url"] is None
    assert horse_client.get(f"/horses/{absent['id']}/photo").status_code == 404


def test_failed_commit_keeps_the_previous_photo(
    horse_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Une panne ne doit ni confirmer ni appliquer partiellement un remplacement de photo."""
    horse = post(horse_client, "/horses", {"name": "Serein", "photo": photo()}).json()
    content = horse_client.get(horse["photo_url"]).content
    commit = Session.commit

    def fail_horse_commit(database: Session) -> None:
        """Échouer seulement après la construction de la fiche renvoyée par UPDATE."""
        if any(isinstance(item, Horse) for item in database.identity_map.values()):
            raise SQLAlchemyError("détail SQL privé")
        commit(database)

    monkeypatch.setattr(Session, "commit", fail_horse_commit)
    result = put(horse_client, horse, {"name": "Refusé", "photo": None})
    assert result.status_code == 503
    assert horse_client.get(f"/horses/{horse['id']}").json() == horse
    assert horse_client.get(horse["photo_url"]).content == content


def test_export_includes_the_owners_photos_only(
    horse_client: TestClient, database_engine: Engine, mailbox: Mailbox
) -> None:
    """Ajouter les photos à l'archive du compte sans charger celles d'un autre carnet."""
    first = post(horse_client, "/horses", {"name": "Serein", "photo": photo()}).json()
    content = horse_client.get(first["photo_url"]).content
    post(horse_client, "/auth/logout", {})
    register_verified(horse_client, mailbox, email="other@example.com")
    login(horse_client, email="other@example.com")
    other = post(horse_client, "/horses", {"name": "Autre", "photo": photo()}).json()
    with Session(database_engine) as database:
        owner = database.scalar(select(User).where(User.email == "laura@example.com"))
        assert owner is not None
        exported = io.BytesIO()
        with ZipFile(exported, "w") as archive:
            add_photos_to_export(archive, database, owner.id)
    with ZipFile(io.BytesIO(exported.getvalue())) as archive:
        assert archive.read(f"photos/{first['id']}.webp") == content
        assert f"photos/{other['id']}.webp" not in archive.namelist()


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_photo_processing_leaves_http_loop_available(
    horse_client: TestClient, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Maintenir une conversion en cours et vérifier la santé HTTP avant sa libération."""
    path = "/horses"
    payload = {"name": "Après", "photo": photo(size=(32, 32))}
    if method == "PUT":
        horse = post(horse_client, path, {"name": "Avant"}).json()
        path += f"/{horse['id']}"
        payload["revision"] = horse["revision"]
    started, release = Event(), Event()
    on_event_loop: list[bool] = []
    original = photo_processing.normalize_photo

    def paused(value: object) -> bytes | None:
        """Observer le contexte réel de conversion sans changer les pixels produits."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_event_loop.append(False)
        else:
            on_event_loop.append(True)
        started.set()
        assert release.wait(5), "Le test doit libérer la conversion"
        return original(value)

    monkeypatch.setattr(photo_processing, "normalize_photo", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        upload = pool.submit(
            horse_client.request,
            method,
            path,
            json=payload,
            headers=csrf_headers(horse_client),
        )
        try:
            assert started.wait(3)
            assert on_event_loop == [False]
            assert horse_client.get("/health").status_code == 200
            assert not upload.done()
        finally:
            release.set()
        assert upload.result(timeout=5).status_code == (201 if method == "POST" else 200)


def test_photo_capacity_rejects_concurrent_conversion_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuser une seconde conversion sans attente, puis rendre la capacité disponible."""
    started, release = Event(), Event()
    original = photo_processing.normalize_photo
    value = photo(size=(32, 32))

    def paused(value: object) -> bytes | None:
        """Occuper réellement la capacité pour exercer le refus concurrent."""
        started.set()
        assert release.wait(5), "Le test doit libérer la conversion"
        return original(value)

    monkeypatch.setattr(photo_processing, "normalize_photo", paused)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(photo_processing.process_photo, value)
        try:
            assert started.wait(3)
            with pytest.raises(HTTPException) as busy:
                photo_processing.process_photo(value)
            assert busy.value.status_code == 503
            detail = cast(dict[str, object], busy.value.detail)
            assert detail["code"] == "photo_processing_busy"
            assert busy.value.headers == {"Retry-After": "1"}
            # Retirer une photo ne consomme aucune capacité de décodage.
            assert photo_processing.process_photo(None) is None
        finally:
            release.set()
        assert first.result(timeout=5) is not None
    assert photo_processing.process_photo(value) is not None


def test_photo_capacity_is_released_after_invalid_input() -> None:
    """Une image refusée ne doit pas immobiliser la place de traitement du processus."""
    with pytest.raises(HTTPException) as rejected:
        photo_processing.process_photo("data:image/png;base64,@@@")
    assert rejected.value.status_code == 422
    detail = cast(dict[str, object], rejected.value.detail)
    assert detail["fields"] == ["photo"]
    assert photo_processing.process_photo(photo(size=(32, 32))) is not None
