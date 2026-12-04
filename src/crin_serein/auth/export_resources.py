"""Borner les ressources d'un export, jusqu'à la fin de son téléchargement.

Une seule réservation par processus couvre préparation et envoi, sans file d'attente.
Les budgets portent sur les données non compressées, les lignes et la durée de
génération. La réponse libère le SQL avant le téléchargement et lit le fichier par blocs.
"""

import asyncio
import math
import time
from collections.abc import Iterator
from dataclasses import dataclass
from threading import BoundedSemaphore
from typing import IO

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from crin_serein.auth.services import auth_error
from crin_serein.core.config import Settings

# Deux fichiers au plus utilisent chacun ce tampon avant de basculer vers un
# fichier temporaire privé ; l'archive finale est envoyée par blocs indépendants.
EXPORT_SPOOL_BYTES = 1024 * 1024
EXPORT_CHUNK_BYTES = 64 * 1024
_export_slot = BoundedSemaphore(1)


@dataclass
class ExportReservation:
    """Libérer exactement une fois la capacité, y compris si le client se déconnecte."""

    released: bool = False

    def release(self) -> None:
        """Rendre la place après fermeture du fichier ou échec de préparation."""
        if not self.released:
            self.released = True
            _export_slot.release()


def reserve_export() -> ExportReservation:
    """Refuser immédiatement un second export, sans retenir un thread ou un verrou SQL."""
    if not _export_slot.acquire(blocking=False):
        raise auth_error(
            503, "data_export_busy", "Un export est déjà en cours. Réessayez dans un instant.", 1
        )
    return ExportReservation()


class ExportBudget:
    """Partager les plafonds entre JSON, CSV, photos et instructions PostgreSQL."""

    def __init__(self, settings: Settings) -> None:
        """Démarrer le budget avant les verrous et la nouvelle preuve du mot de passe."""
        self.maximum_bytes = settings.data_export_max_bytes
        self.maximum_rows = settings.data_export_max_rows
        self.deadline = time.monotonic() + settings.data_export_timeout_seconds
        self.bytes_written = 0
        self.rows_written = 0

    def check_time(self) -> None:
        """Interrompre la préparation avant de produire un téléchargement incomplet."""
        if time.monotonic() >= self.deadline:
            raise export_timeout()

    def count_row(self) -> None:
        """Compter chaque ligne, y compris une photo et les métadonnées de session."""
        self.check_time()
        if self.rows_written >= self.maximum_rows:
            raise export_too_large()
        self.rows_written += 1

    def count_bytes(self, size: int) -> None:
        """Compter les octets avant écriture ; la compression ne contourne pas le plafond."""
        self.check_time()
        if size > self.maximum_bytes - self.bytes_written:
            raise export_too_large()
        self.bytes_written += size

    def write(self, destination: IO[bytes], content: bytes) -> None:
        """Appliquer le budget à la copie logique, sans compter deux fois son transfert ZIP."""
        self.count_bytes(len(content))
        destination.write(content)

    def prepare_query(self, database: Session) -> None:
        """Borner aussi les attentes SQL et chaque FETCH du curseur PostgreSQL.

        SET LOCAL disparaît au commit ou au rollback : le pool ne transmet aucune
        temporisation à la requête suivante. La valeur est liée comme un paramètre.
        """
        self.check_time()
        if database.get_bind().dialect.name == "postgresql":
            milliseconds = max(1, math.ceil((self.deadline - time.monotonic()) * 1000))
            database.execute(select(func.set_config("statement_timeout", str(milliseconds), True)))


def export_too_large() -> HTTPException:
    """Expliquer le refus sans renvoyer une archive tronquée ni exposer son contenu."""
    return auth_error(
        413,
        "data_export_too_large",
        "Le volume dépasse la limite de cet export. Contactez le support pour obtenir vos données.",
    )


def export_timeout() -> HTTPException:
    """Rendre un dépassement de préparation réessayable avant le premier octet du ZIP."""
    return auth_error(
        503,
        "data_export_timed_out",
        "La préparation de l'export a dépassé le délai autorisé. Réessayez plus tard.",
        1,
    )


class DataExportResponse(StreamingResponse):
    """Envoyer le ZIP déjà terminé puis fermer fichier et réservation dans tous les cas."""

    def __init__(
        self, archive: IO[bytes], reservation: ExportReservation, download_seconds: int
    ) -> None:
        """Calculer la longueur sans copier le fichier ; un client lent ne garde pas la place."""
        self.archive = archive
        self.reservation = reservation
        self.download_seconds = download_seconds
        size = archive.seek(0, 2)
        archive.seek(0)
        super().__init__(
            self.chunks(),
            media_type="application/zip",
            headers={
                "Content-Length": str(size),
                "Content-Disposition": 'attachment; filename="crin-serein-donnees.zip"',
                "Cache-Control": "no-store",
            },
        )

    def chunks(self) -> Iterator[bytes]:
        """Lire dans le pool de threads Starlette par blocs de taille fixe."""
        while chunk := self.archive.read(EXPORT_CHUNK_BYTES):
            yield chunk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Nettoyer aussi sur déconnexion, annulation ou panne pendant l'envoi ASGI."""
        try:
            async with asyncio.timeout(self.download_seconds):
                await super().__call__(scope, receive, send)
        finally:
            try:
                self.archive.close()
            finally:
                self.reservation.release()
