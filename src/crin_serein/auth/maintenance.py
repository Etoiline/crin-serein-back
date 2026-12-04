"""Nettoyer les quotas expirés en tâche de fond, même en démo et sans emails.

La purge passe par le pool métier pour préserver les connexions réservées aux quotas.
"""

import asyncio
import logging
from datetime import datetime

from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from crin_serein.auth.models import AuthRateLimit
from crin_serein.auth.security import now_utc
from crin_serein.core.config import Settings

logger = logging.getLogger(__name__)


def purge_expired_rate_limits(engine: Engine, batch_size: int, now: datetime | None = None) -> int:
    """Retirer un lot de compteurs expirés en commençant par les plus anciens.

    Sur PostgreSQL, SKIP LOCKED laisse les lignes occupées au prochain passage.
    La transaction garde les verrous du lot sélectionné jusqu'au commit.
    """
    if batch_size <= 0:
        raise ValueError("La taille du lot de purge doit être strictement positive")
    instant = now if now is not None else now_utc()
    candidates = (
        select(AuthRateLimit.key)
        .where(AuthRateLimit.expires_at <= instant)
        .order_by(AuthRateLimit.expires_at, AuthRateLimit.key)
        .limit(batch_size)
    )
    if engine.dialect.name == "postgresql":
        candidates = candidates.with_for_update(skip_locked=True)
    with Session(engine) as database:
        keys = list(database.scalars(candidates))
        if not keys:
            return 0
        # Le second contrôle épargne un compteur renouvelé entre les deux requêtes
        # sur SQLite, qui ne dispose pas de verrou de ligne FOR UPDATE.
        deleted = list(
            database.scalars(
                delete(AuthRateLimit)
                .where(AuthRateLimit.key.in_(keys), AuthRateLimit.expires_at <= instant)
                .returning(AuthRateLimit.key)
            )
        )
        database.commit()
    return len(deleted)


async def rate_limit_cleanup_loop(
    engine: Engine, settings: Settings, stopped: asyncio.Event
) -> None:
    """Nettoyer un lot au démarrage puis à chaque intervalle jusqu'à l'arrêt.

    Le travail SQL s'exécute dans un thread. Le délai entre les lots laisse de
    la place aux requêtes métier et l'arrêt interrompt cette attente.
    """
    while not stopped.is_set():
        try:
            await asyncio.to_thread(
                purge_expired_rate_limits, engine, settings.rate_limit_cleanup_batch_size
            )
        except Exception:
            # Un message générique protège les paramètres SQL et les empreintes.
            logger.error("La purge des quotas est indisponible ; reprise au prochain passage.")
        try:
            await asyncio.wait_for(
                stopped.wait(), timeout=settings.rate_limit_cleanup_interval_seconds
            )
        except TimeoutError:
            pass
