"""Nettoyer les quotas et accès inutilisables en tâche de fond, même en démo.

Les purges passent par le pool métier et confirment chaque lot séparément afin
de libérer ses verrous avant de travailler sur une autre catégorie.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from crin_serein.auth.models import AccountToken, AuthRateLimit, AuthSession, EmailChangeRequest
from crin_serein.auth.security import now_utc
from crin_serein.core.config import Settings
from crin_serein.db.base import Base

logger = logging.getLogger(__name__)


def _purge_batch[Key](
    engine: Engine,
    model: type[Base],
    key: InstrumentedAttribute[Key],
    timestamp: InstrumentedAttribute[datetime] | InstrumentedAttribute[datetime | None],
    instant: datetime,
    batch_size: int,
) -> int:
    """Retirer un lot dont la date d'expiration ou de révocation est atteinte.

    Sur PostgreSQL, SKIP LOCKED laisse les lignes occupées au prochain passage.
    Le contrôle répété en SQL préserve une ligne dont l'état a changé entre
    sélection et suppression sur SQLite, qui ne dispose pas de verrou de ligne.
    """
    if batch_size <= 0:
        raise ValueError("La taille du lot de purge doit être strictement positive")
    eligible = timestamp <= instant
    candidates = select(key).where(eligible).order_by(timestamp, key).limit(batch_size)
    if engine.dialect.name == "postgresql":
        candidates = candidates.with_for_update(skip_locked=True)
    with Session(engine) as database:
        keys = list(database.scalars(candidates))
        if not keys:
            return 0
        deleted = list(
            database.scalars(delete(model).where(key.in_(keys), eligible).returning(key))
        )
        database.commit()
    return len(deleted)


def purge_expired_rate_limits(engine: Engine, batch_size: int, now: datetime | None = None) -> int:
    """Retirer un lot de compteurs expirés en commençant par les plus anciens."""
    instant = now if now is not None else now_utc()
    return _purge_batch(
        engine, AuthRateLimit, AuthRateLimit.key, AuthRateLimit.expires_at, instant, batch_size
    )


def purge_authentication_records(
    engine: Engine, batch_size: int, now: datetime | None = None
) -> int:
    """Nettoyer un lot par catégorie, avec un instant commun à tout le passage.

    Les sessions révoquées et celles à échéance absolue atteinte ont des lots
    distincts pour exploiter leurs index et traiter les deux catégories à chaque
    passage. Les liens consommés ou annulés attendent leur date d'expiration.
    """
    instant = now if now is not None else now_utc()
    batches = (
        (AuthSession, AuthSession.id, AuthSession.revoked_at),
        (AuthSession, AuthSession.id, AuthSession.expires_at),
        (AccountToken, AccountToken.id, AccountToken.expires_at),
        (EmailChangeRequest, EmailChangeRequest.id, EmailChangeRequest.expires_at),
    )
    return sum(
        _purge_batch(engine, model, key, timestamp, instant, batch_size)
        for model, key, timestamp in batches
    )


async def rate_limit_cleanup_loop(
    engine: Engine, settings: Settings, stopped: asyncio.Event
) -> None:
    """Piloter la purge des compteurs avec les réglages qui lui sont propres."""
    await _cleanup_loop(
        engine,
        purge_expired_rate_limits,
        settings.rate_limit_cleanup_batch_size,
        settings.rate_limit_cleanup_interval_seconds,
        stopped,
        "La purge des quotas est indisponible ; reprise au prochain passage.",
    )


async def auth_cleanup_loop(engine: Engine, settings: Settings, stopped: asyncio.Event) -> None:
    """Piloter la purge des sessions et liens indépendamment des autres tâches."""
    await _cleanup_loop(
        engine,
        purge_authentication_records,
        settings.auth_cleanup_batch_size,
        settings.auth_cleanup_interval_seconds,
        stopped,
        "La purge des accès expirés est indisponible ; reprise au prochain passage.",
    )


async def _cleanup_loop(
    engine: Engine,
    sweep: Callable[[Engine, int], int],
    batch_size: int,
    interval_seconds: int,
    stopped: asyncio.Event,
    failure_message: str,
) -> None:
    """Nettoyer au démarrage puis à chaque intervalle jusqu'à l'arrêt.

    Le travail SQL s'exécute dans un thread. Le délai entre les passages laisse de
    la place aux requêtes métier et l'arrêt interrompt cette attente.
    """
    while not stopped.is_set():
        try:
            await asyncio.to_thread(sweep, engine, batch_size)
        except Exception:
            # Un message générique protège les paramètres SQL et les empreintes.
            logger.error(failure_message)
        try:
            await asyncio.wait_for(stopped.wait(), timeout=interval_seconds)
        except TimeoutError:
            pass
