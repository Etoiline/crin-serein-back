"""Vérifier les photos privées, leur validation et leur transaction avec la fiche."""

import base64
import io
from uuid import UUID
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import Engine, inspect, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.horses.models import Horse
from crin_serein.horses.photos import add_photos_to_export
from tests.auth_support import Mailbox, csrf_headers, login, post, register_verified
from tests.test_horses import put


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


def test_photo_is_preserved_replaced_removed_and_deleted(horse_client: TestClient) -> None:
    """Ne changer la photo que sur demande explicite, dans la même écriture que le nom."""
    horse = post(horse_client, "/horses", {"name": "Serein", "photo": photo()}).json()
    original = horse_client.get(horse["photo_url"]).content
    preserved = put(horse_client, horse["id"], {"name": "Serein du pré"}).json()
    assert preserved["photo_url"] == horse["photo_url"]
    assert horse_client.get(preserved["photo_url"]).content == original
    replaced = put(horse_client, horse["id"], {"name": "Serein", "photo": photo("JPEG", (100, 50))})
    assert replaced.status_code == 200
    updated = replaced.json()
    assert updated["photo_url"] != preserved["photo_url"]
    removed = put(horse_client, horse["id"], {"name": "Serein", "photo": None}).json()
    assert removed["photo_url"] is None
    assert horse_client.get(updated["photo_url"]).status_code == 404
    restored = put(horse_client, horse["id"], {"name": "Serein", "photo": photo()}).json()
    result = horse_client.delete(
        f"/horses/{horse['id']}",
        headers={**csrf_headers(horse_client), "Content-Type": "application/json"},
    )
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
    response = put(horse_client, horse["id"], {"name": "Refusé", "photo": value})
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
    assert horse_client.get(horse["photo_url"]).status_code == 404
    assert put(horse_client, horse["id"], {"name": "Refusé", "photo": photo()}).status_code == 404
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
        """Laisser fonctionner les sessions et échouer seulement sur l'écriture métier."""
        if any(isinstance(item, Horse) for item in database.dirty):
            raise SQLAlchemyError("détail SQL privé")
        commit(database)

    monkeypatch.setattr(Session, "commit", fail_horse_commit)
    result = put(horse_client, horse["id"], {"name": "Refusé", "photo": None})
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
