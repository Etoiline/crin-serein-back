"""Créer le moteur PostgreSQL et fournir une session par requête."""

from collections.abc import Iterator
from typing import Annotated, cast

from fastapi import Depends, Request
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session

from crin_serein.core.config import Settings


def create_database_engine(settings: Settings) -> Engine:
    """Limiter l'attente de connexion et vérifier les connexions réutilisées du pool."""
    return create_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_timeout=5,
        connect_args=settings.database_connect_args,
    )


def get_engine(request: Request) -> Engine:
    """Retrouver le moteur attaché à cette application, y compris dans les tests."""
    return cast(Engine, request.app.state.database_engine)


def get_session(engine: Annotated[Engine, Depends(get_engine)]) -> Iterator[Session]:
    """Fermer la session après la requête ; les services décideront de leurs commits."""
    with Session(engine) as session:
        yield session
