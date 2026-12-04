"""Fournir les pools SQL et délimiter la durée de vie des sessions HTTP."""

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


def create_rate_limit_engine(settings: Settings, database_engine: Engine) -> Engine:
    """Réserver deux connexions autonomes aux quotas, hors du pool des requêtes.

    La transaction du compteur doit pouvoir confirmer si le pool métier est plein.
    Les tests sur fichier SQLite exercent des pools séparés. En mémoire, partager
    le moteur permet de retrouver la même base de test.
    """
    sqlite = database_engine.dialect.name == "sqlite"
    if sqlite and database_engine.url.database in (None, "", ":memory:"):
        return database_engine
    return create_engine(
        database_engine.url,
        pool_size=2,
        max_overflow=0,
        pool_timeout=1,
        pool_pre_ping=True,
        connect_args={"check_same_thread": False} if sqlite else settings.database_connect_args,
    )


def get_engine(request: Request) -> Engine:
    """Retrouver le moteur attaché à cette application, y compris dans les tests."""
    return cast(Engine, request.app.state.database_engine)


def get_rate_limit_engine(request: Request) -> Engine:
    """Retrouver le pool autonome des compteurs sans emprunter de connexion métier."""
    return cast(Engine, request.app.state.rate_limit_engine)


def get_session(
    request: Request, engine: Annotated[Engine, Depends(get_engine)]
) -> Iterator[Session]:
    """Ouvrir une nouvelle session SQLAlchemy pour chaque requête.

    GET et HEAD gardent les objets chargés après le commit d'activité pour éviter
    de relire l'identité. Les autres méthodes expirent les objets après commit.
    """
    with Session(engine, expire_on_commit=request.method not in {"GET", "HEAD"}) as session:
        yield session
