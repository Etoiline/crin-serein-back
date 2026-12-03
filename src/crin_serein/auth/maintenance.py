"""Purger les compteurs expirés hors du traitement des demandes de quota.

Chaque passage limite ses suppressions et utilise le pool métier, en laissant les
deux connexions réservées aux quotas disponibles pour leurs écritures autonomes.
Cette maintenance ne dépend ni des emails ni des suppressions de comptes : elle
reste utile sur l'instance de démonstration et après une période sans trafic.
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
    """Retirer au plus un lot de compteurs expirés, en commençant par les plus anciens.

    L'index d'expiration existant sert à sélectionner les clés sans charger les
    compteurs en objets ORM. Sur PostgreSQL, SKIP LOCKED laisse les compteurs déjà
    utilisés à un prochain passage et répartit les lots entre plusieurs workers.
    La transaction conserve ces verrous jusqu'à la confirmation de la suppression.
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
        # Recontrôler l'expiration protège aussi une fenêtre renouvelée entre les
        # deux instructions sur SQLite, où FOR UPDATE n'est pas disponible.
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
    """Nettoyer un seul lot par intervalle et attendre un arrêt sans temporisation forcée.

    Le premier passage démarre avec l'application. Un retard accumulé se résorbe
    au fil des passages, sans boucle de rattrapage qui monopoliserait la base.
    Une panne ne bloque pas HTTP et sera retentée au prochain intervalle.
    """
    while not stopped.is_set():
        try:
            await asyncio.to_thread(
                purge_expired_rate_limits, engine, settings.rate_limit_cleanup_batch_size
            )
        except Exception:
            # Les erreurs SQL peuvent inclure des paramètres : ne jamais recopier
            # leur contenu ni les empreintes des compteurs dans les journaux.
            logger.error("La purge des quotas est indisponible ; reprise au prochain passage.")
        try:
            await asyncio.wait_for(
                stopped.wait(), timeout=settings.rate_limit_cleanup_interval_seconds
            )
        except TimeoutError:
            pass
