"""Créer le moteur PostgreSQL et fournir une session par requête.

Le moteur métier et le moteur des quotas ont des budgets de connexion distincts afin que
les refus restent comptabilisés sous charge. La dépendance get_session ferme toujours sa
session ; une écriture sans commit explicite n'est pas confirmée.
"""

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

    Un contrôle CSRF ou un verrou de compte peut déjà retenir une connexion SQL.
    Les compteurs doivent pouvoir confirmer leur transaction même si toutes les
    connexions métier sont occupées. Le pool séparé reste borné, sans débordement.
    SQLite en mémoire conserve seulement le moteur unique des tests isolés ; une
    base SQLite sur fichier exerce de vrais pools indépendants dans les tests de charge.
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
    """Isoler la session par requête et conserver l'identité des seules lectures HTTP.

    GET/HEAD confirment l'activité avant les données métier sans expirer les objets
    déjà vérifiés. Il n'existe aucun cache entre requêtes : chaque appel relit la base.
    Les écritures gardent l'expiration après commit et leurs contrôles sous verrou.
    """
    with Session(engine, expire_on_commit=request.method not in {"GET", "HEAD"}) as session:
        yield session
