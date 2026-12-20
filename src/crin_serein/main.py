"""Assembler les routes, les protections HTTP et les ressources de l'API.

La fabrique gère les moteurs SQL, le transport email et les tâches périodiques.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from sqlalchemy import Engine

from crin_serein import __version__
from crin_serein.api.account_data import router as account_data_router
from crin_serein.api.account_security import router as account_security_router
from crin_serein.api.admin import router as admin_router
from crin_serein.api.auth import router as auth_router
from crin_serein.api.care import router as care_router
from crin_serein.api.health import router as health_router
from crin_serein.api.horses import router as horses_router
from crin_serein.api.reminders import router as reminders_router
from crin_serein.api.terms import router as terms_router
from crin_serein.auth.deletion import deletion_loop
from crin_serein.auth.emails import EmailSender, SmtpEmailSender
from crin_serein.auth.maintenance import auth_cleanup_loop, rate_limit_cleanup_loop
from crin_serein.core.config import Settings, get_settings
from crin_serein.core.errors import configure_exception_handlers
from crin_serein.core.middleware import configure_http_middleware
from crin_serein.db.session import create_database_engine, create_rate_limit_engine
from crin_serein.demo.access import require_demo_access
from crin_serein.demo.seed import demo_loop, seed_demo


def create_app(
    settings: Settings | None = None,
    engine: Engine | None = None,
    email_sender: EmailSender | None = None,
) -> FastAPI:
    """Créer une API à partir des ressources injectées ou des réglages du service.

    app.state donne aux dépendances les ressources de cette instance.
    """
    configuration = settings if settings is not None else get_settings()
    database_engine = engine if engine is not None else create_database_engine(configuration)
    rate_limit_engine = create_rate_limit_engine(configuration, database_engine)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        """Arrêter les tâches périodiques avant de fermer les pools SQL."""
        stopped = asyncio.Event()
        # Vérifier la base et préparer le carnet de démo avant d'accepter les requêtes.
        if configuration.demo_mode:
            await asyncio.to_thread(seed_demo, database_engine, configuration)
        demo_worker = (
            asyncio.create_task(demo_loop(database_engine, configuration, stopped))
            if configuration.demo_mode
            else None
        )
        # Les tests à transport injecté déclenchent eux-mêmes les tâches de suppression.
        worker = (
            asyncio.create_task(
                deletion_loop(
                    database_engine, configuration, application.state.email_sender, stopped
                )
            )
            if configuration.account_jobs_enabled
            and email_sender is None
            and configuration.email_mode != "disabled"
            else None
        )
        # Les purges techniques fonctionnent aussi en démo et sans transport email.
        cleanup_worker = (
            asyncio.create_task(rate_limit_cleanup_loop(database_engine, configuration, stopped))
            if configuration.rate_limit_cleanup_enabled
            else None
        )
        auth_cleanup_worker = (
            asyncio.create_task(auth_cleanup_loop(database_engine, configuration, stopped))
            if configuration.auth_cleanup_enabled
            else None
        )
        try:
            yield
        finally:
            stopped.set()
            if worker is not None:
                await worker
            if demo_worker is not None:
                await demo_worker
            if cleanup_worker is not None:
                await cleanup_worker
            if auth_cleanup_worker is not None:
                await auth_cleanup_worker
            if rate_limit_engine is not database_engine:
                rate_limit_engine.dispose()
            database_engine.dispose()

    application = FastAPI(
        title=configuration.app_name,
        description=(
            "API Crin Serein : comptes, sessions, chevaux, soins, rappels "
            "et disponibilité du service."
        ),
        version=__version__,
        lifespan=lifespan,
        dependencies=[Depends(require_demo_access)],
    )
    application.state.database_engine = database_engine
    application.state.rate_limit_engine = rate_limit_engine
    application.state.settings = configuration
    application.state.email_sender = (
        email_sender if email_sender is not None else SmtpEmailSender(configuration)
    )
    application.state.email_sender_injected = email_sender is not None

    configure_exception_handlers(application)
    configure_http_middleware(application, configuration)
    application.include_router(auth_router)
    application.include_router(account_security_router)
    application.include_router(account_data_router)
    application.include_router(admin_router)
    application.include_router(terms_router)
    application.include_router(horses_router)
    application.include_router(care_router)
    application.include_router(reminders_router)
    application.include_router(health_router)
    return application
