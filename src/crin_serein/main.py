"""Construire l'application FastAPI et gérer la durée de vie du moteur SQLAlchemy."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import Engine

from crin_serein import __version__
from crin_serein.api.health import router as health_router
from crin_serein.core.config import Settings, get_settings
from crin_serein.db.session import create_database_engine


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    """Permettre aux tests d'injecter leur configuration et leur moteur isolés."""
    configuration = settings if settings is not None else get_settings()
    database_engine = engine if engine is not None else create_database_engine(configuration)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        """Libérer les connexions quand le serveur ou le client de test s'arrête."""
        try:
            yield
        finally:
            database_engine.dispose()

    application = FastAPI(
        title=configuration.app_name,
        description="Socle technique de l'API Crin Serein.",
        version=__version__,
        lifespan=lifespan,
    )
    application.state.database_engine = database_engine
    application.include_router(health_router)
    return application
