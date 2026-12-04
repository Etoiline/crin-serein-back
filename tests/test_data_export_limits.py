"""Exercer les budgets et le nettoyage des exports sans conserver de données réelles.

Un carnet dépasse plusieurs lots SQL et les tampons sont volontairement minuscules.
Les échanges ASGI provoquent une déconnexion avant ou après le premier bloc : le
fichier et la capacité doivent toujours être rendus, même sans épuiser le générateur.
"""

import asyncio
import json
from collections.abc import Iterable, Iterator
from tempfile import SpooledTemporaryFile
from typing import IO, Any, cast
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from starlette.requests import ClientDisconnect
from starlette.types import Message

from crin_serein.auth import data_export
from crin_serein.auth.export_resources import (
    EXPORT_CHUNK_BYTES,
    DataExportResponse,
    ExportBudget,
    reserve_export,
)
from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.care.models import CareType
from crin_serein.core.config import Settings
from crin_serein.horses.models import Horse
from tests.auth_support import PASSWORD, Mailbox, login, post, register_verified


@pytest.fixture
def export_case(database_engine: Engine) -> Iterator[tuple[Session, User]]:
    """Créer plus de deux lots de fiches et une photo privée à travers les vrais modèles."""
    now = now_utc()
    with Session(database_engine) as database:
        owner = User(id=uuid4(), email="export@example.com", is_active=True, created_at=now)
        other = User(id=uuid4(), email="other@example.com", is_active=True, created_at=now)
        database.add_all([owner, other, CareType(id=uuid4(), code="vaccin", label="Vaccin")])
        database.flush()
        for index in range(205):
            database.add(
                Horse(
                    id=uuid4(),
                    owner_id=owner.id,
                    name=f"=Cheval {index}",
                    notes="Texte privé avec accents et retour\nà la ligne.",
                    photo_data=b"photo personnelle" if index == 0 else None,
                    photo_version=uuid4() if index == 0 else None,
                    created_at=now,
                    updated_at=now,
                )
            )
        database.add(
            Horse(
                owner_id=other.id,
                name="Carnet étranger",
                photo_data=b"photo etrangere",
                photo_version=uuid4(),
                created_at=now,
                updated_at=now,
            )
        )
        database.commit()
        yield database, owner


@pytest.fixture
def spools(monkeypatch: pytest.MonkeyPatch) -> list[IO[bytes]]:
    """Observer les fichiers réels et leur fermeture sans changer la logique de débordement."""
    opened: list[IO[bytes]] = []

    def create(*args: Any, **kwargs: Any) -> IO[bytes]:
        """Garder une référence de contrôle, pas une copie de leur contenu."""
        spool = SpooledTemporaryFile(*args, **kwargs)
        opened.append(spool)
        return spool

    monkeypatch.setattr(data_export, "SpooledTemporaryFile", create)
    monkeypatch.setattr(data_export, "EXPORT_SPOOL_BYTES", 128)
    return opened


def test_large_export_reads_bounded_batches_and_spills_without_losing_data(
    export_case: tuple[Session, User], settings: Settings, spools: list[IO[bytes]]
) -> None:
    """Tous les objets restent présents ; aucun lot de fiches ne dépasse cent lignes."""
    database, user = export_case
    batches: list[int] = []
    original = data_export.records

    def observed(values: Iterable[object], fields: tuple[str, ...]) -> Iterator[dict[str, object]]:
        """Matérialiser uniquement le lot observé pour rendre sa taille vérifiable."""
        batch = list(values)
        if fields is data_export.HORSE_FIELDS:
            batches.append(len(batch))
        yield from original(batch, fields)

    with (
        patch.object(data_export, "records", side_effect=observed),
        patch.object(
            SpooledTemporaryFile,
            "rollover",
            autospec=True,
            side_effect=SpooledTemporaryFile.rollover,
        ) as rollover,
    ):
        archive = data_export.build_data_export(database, user, now_utc(), ExportBudget(settings))
    try:
        assert batches == [100, 100, 5]
        assert len(spools) == 2
        assert rollover.call_count == 2
        assert spools[1].closed
        # Le fichier réel dépasse le tampon imposé, sans produire de copie getvalue().
        assert archive.seek(0, 2) > 128
        with ZipFile(archive) as zipped:
            data = json.loads(zipped.read("donnees.json"))
            assert len(data["chevaux"]) == 205
            assert data["format_version"] == 1
            assert "Carnet étranger" not in str(data)
            assert zipped.read("chevaux.csv").startswith(b"\xef\xbb\xbf")
            assert "'=Cheval" in zipped.read("chevaux.csv").decode("utf-8-sig")
            photos = [name for name in zipped.namelist() if name.startswith("photos/")]
            assert len(photos) == 1
            assert zipped.read(photos[0]) == b"photo personnelle"
    finally:
        archive.close()
    assert all(spool.closed for spool in spools)


@pytest.mark.parametrize("limit", ["data_export_max_bytes", "data_export_max_rows"])
def test_export_accepts_exact_budget_and_refuses_one_less_without_leaking_files(
    export_case: tuple[Session, User], settings: Settings, spools: list[IO[bytes]], limit: str
) -> None:
    """La limite ne retire jamais silencieusement les derniers octets ou la dernière photo."""
    database, user = export_case
    now = now_utc()
    budget = ExportBudget(settings)
    data_export.build_data_export(database, user, now, budget).close()
    maximum = budget.bytes_written if limit.endswith("bytes") else budget.rows_written
    exact = settings.model_copy(update={limit: maximum})
    data_export.build_data_export(database, user, now, ExportBudget(exact)).close()
    smaller = settings.model_copy(update={limit: maximum - 1})
    with pytest.raises(HTTPException) as refused:
        data_export.build_data_export(database, user, now, ExportBudget(smaller))
    assert refused.value.status_code == 413
    assert cast(dict[str, object], refused.value.detail)["code"] == "data_export_too_large"
    assert all(spool.closed for spool in spools)


def test_export_closes_files_when_deadline_expires_during_a_table(
    export_case: tuple[Session, User], settings: Settings, spools: list[IO[bytes]]
) -> None:
    """Dépasser le budget entre deux lignes ferme aussi le membre ZIP encore ouvert."""
    database, user = export_case
    budget = ExportBudget(settings)
    original = data_export.records

    def expired(values: Iterable[object], fields: tuple[str, ...]) -> Iterator[dict[str, object]]:
        """Avancer l'horloge logique sans ralentir ni modifier l'horloge asyncio globale."""
        for row in original(values, fields):
            if fields is data_export.HORSE_FIELDS:
                budget.deadline = 0
            yield row

    with patch.object(data_export, "records", side_effect=expired):
        with pytest.raises(HTTPException) as refused:
            data_export.build_data_export(database, user, now_utc(), budget)
    assert refused.value.status_code == 503
    assert cast(dict[str, object], refused.value.detail)["code"] == "data_export_timed_out"
    assert all(spool.closed for spool in spools)


def test_archive_write_failure_closes_both_temporary_files(
    export_case: tuple[Session, User], settings: Settings, spools: list[IO[bytes]]
) -> None:
    """Une panne de stockage se propage sans laisser les données privées ouvertes."""
    database, user = export_case
    with patch.object(ZipFile, "writestr", side_effect=OSError("stockage indisponible")):
        with pytest.raises(OSError):
            data_export.build_data_export(database, user, now_utc(), ExportBudget(settings))
    assert len(spools) == 2 and all(spool.closed for spool in spools)


@pytest.mark.parametrize("disconnect", ["start", "body", "none", "timeout", "cancelled"])
def test_response_bounds_blocks_and_releases_capacity_even_before_iteration(
    disconnect: str,
) -> None:
    """La capacité couvre l'envoi puis revient après succès ou déconnexion ASGI réelle."""
    archive = SpooledTemporaryFile(max_size=128, mode="w+b")
    content = b"x" * (2 * EXPORT_CHUNK_BYTES + 3)
    archive.write(content)
    reservation = reserve_export()
    response = DataExportResponse(archive, reservation, 1 if disconnect == "timeout" else 60)
    bodies: list[bytes] = []

    async def receive() -> Message:
        """Le protocole ASGI 2.4 signale la déconnexion par une erreur d'envoi."""
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        """Un second export reste refusé tant que le premier est en cours de transfert."""
        with pytest.raises(HTTPException) as busy:
            reserve_export()
        assert busy.value.status_code == 503
        assert busy.value.headers == {"Retry-After": "1"}
        if message["type"] == "http.response.start":
            if disconnect == "start":
                raise OSError("déconnexion")
            if disconnect == "cancelled":
                raise asyncio.CancelledError
            if disconnect == "timeout":
                await asyncio.Event().wait()
        else:
            bodies.append(message["body"])
            if disconnect == "body":
                raise OSError("déconnexion")

    async def exchange() -> None:
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)

    try:
        if disconnect == "none":
            asyncio.run(exchange())
            assert b"".join(bodies) == content
            assert all(len(body) <= EXPORT_CHUNK_BYTES for body in bodies)
        else:
            expected = {
                "timeout": TimeoutError,
                "cancelled": asyncio.CancelledError,
            }.get(disconnect, ClientDisconnect)
            with pytest.raises(expected):
                asyncio.run(exchange())
        assert archive.closed and reservation.released
        next_reservation = reserve_export()
        next_reservation.release()
    finally:
        archive.close()
        reservation.release()


def test_http_failure_releases_export_capacity_and_returns_the_standard_error(
    auth_client: TestClient, mailbox: Mailbox, spools: list[IO[bytes]], settings: Settings
) -> None:
    """Un export trop gros refuse avant ZIP, puis une nouvelle tentative reste possible."""
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    with patch.object(settings, "data_export_max_bytes", 1):
        response = post(auth_client, "/auth/data-export", {"current_password": PASSWORD})
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "data_export_too_large"
    assert response.headers["cache-control"] == "no-store"
    assert "Content-Disposition" not in response.headers
    assert all(spool.closed for spool in spools)
    assert post(auth_client, "/auth/data-export", {"current_password": PASSWORD}).status_code == 200
    assert all(spool.closed for spool in spools)
