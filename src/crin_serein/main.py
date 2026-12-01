"""Assembler l'API, ses ressources et les règles communes à toutes les réponses.

La fabrique create_app permet d'injecter une configuration, un moteur et un
transport email pour les tests. Les routes gardent la logique des parcours ;
ce module centralise leur protection contre le cache, le format des refus et
le masquage des erreurs techniques. La fermeture libère le pool SQLAlchemy,
sans créer ni supprimer les tables ou les données.

La durée de vie de l'application encadre aussi les traitements périodiques et leur
arrêt. Les ressources injectées dans les tests traversent les mêmes routes et
protections ; seule leur implémentation est remplacée, sans charger la configuration
privée de travail.
"""

import asyncio
import ipaddress
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException
from starlette.middleware.base import RequestResponseEndpoint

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
from crin_serein.core.config import Settings, get_settings
from crin_serein.core.http import RequestBodyLimitMiddleware
from crin_serein.db.session import create_database_engine, create_rate_limit_engine
from crin_serein.demo.access import require_demo_access
from crin_serein.demo.seed import demo_loop, seed_demo


def is_private_path(path: str) -> bool:
    """Interdire le cache des réponses privées, y compris des listes administratives."""
    return path.startswith(
        (
            "/auth/",
            "/admin/",
            "/terms/",
            "/horses",
            "/care-types",
            "/care-events",
            "/care-reminders",
        )
    )


def is_care_path(path: str) -> bool:
    """Reconnaître les champs des soins sans confondre leur préfixe avec une fiche cheval."""
    parts = path.strip("/").split("/")
    return parts[0] in ("care-types", "care-events") or (
        len(parts) >= 3 and parts[0] == "horses" and parts[2] == "care-events"
    )


def is_reminder_path(path: str) -> bool:
    """Identifier les contrats de rappel indépendamment des champs de fiche cheval."""
    parts = path.strip("/").split("/")
    return parts[0] == "care-reminders" or (
        len(parts) >= 3 and parts[0] == "horses" and parts[2] == "care-reminders"
    )


def create_app(
    settings: Settings | None = None,
    engine: Engine | None = None,
    email_sender: EmailSender | None = None,
) -> FastAPI:
    """Créer une application indépendante avec ses ressources explicites.

    Sans injection, les ressources proviennent des réglages validés du service.
    Dans les tests, l'injection évite toute connexion à la base et au fournisseur
    email locaux. app.state permet aux dépendances de retrouver exactement ces
    ressources plutôt qu'un objet global partagé entre applications.
    """
    configuration = settings if settings is not None else get_settings()
    database_engine = engine if engine is not None else create_database_engine(configuration)
    rate_limit_engine = create_rate_limit_engine(configuration, database_engine)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        """Garder le pool disponible pendant le service puis le libérer à l'arrêt.

        Le finally s'exécute aussi lorsqu'une erreur interrompt le cycle de vie.
        dispose ferme les connexions du moteur ; les données persistantes et le
        volume PostgreSQL ne sont pas concernés par ce nettoyage.
        """
        stopped = asyncio.Event()
        # La restauration initiale échoue avant d'ouvrir HTTP si cette base contient
        # de vrais comptes. Les visites du même jour conservent leurs essais.
        if configuration.demo_mode:
            await asyncio.to_thread(seed_demo, database_engine, configuration)
        demo_worker = (
            asyncio.create_task(demo_loop(database_engine, configuration, stopped))
            if configuration.demo_mode
            else None
        )
        # Un transport injecté est réservé aux tests déterministes, qui exercent
        # explicitement le traitement et son horloge sans tâche concurrente cachée.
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
        try:
            yield
        finally:
            stopped.set()
            if worker is not None:
                await worker
            if demo_worker is not None:
                await demo_worker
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

    @application.middleware("http")
    async def protect_auth_responses(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Protéger les réponses privées et atténuer les retours publics trop rapides.

        Les en-têtes s'appliquent aussi aux erreurs : aucune identité ne doit être
        réutilisée depuis un cache HTTP. L'horloge monotone mesure une durée sans
        dépendre d'un ajustement de l'heure système. Les demandes publiques d'email
        ont un minimum de 250 ms ; cela atténue les différences sans promettre un
        temps de réponse strictement identique dans tous les cas.
        """
        started = time.monotonic()
        if configuration.trusted_proxy_secret is not None and request.url.path not in {
            "/health",
            "/health/ready",
        }:
            # Le web écrase ces deux en-têtes ; une connexion directe ne peut donc
            # pas fabriquer son IP en envoyant simplement X-Forwarded-For.
            supplied = request.headers.get("x-crin-proxy", "")
            expected = configuration.trusted_proxy_secret.get_secret_value()
            address = request.headers.get("x-crin-client-ip", "")
            valid_proxy = supplied.isascii() and secrets.compare_digest(supplied, expected)
            try:
                client_ip = ipaddress.ip_address(address).compressed if valid_proxy else None
            except ValueError:
                client_ip = None
            if client_ip is None:
                return JSONResponse(
                    status_code=403,
                    content={"error": {"code": "proxy_required", "message": "Relais web requis."}},
                    headers={"Cache-Control": "no-store"},
                )
            request.scope["client"] = (client_ip, 0)
        response = await call_next(request)
        if is_private_path(request.url.path):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
            if request.url.path in {
                "/auth/register",
                "/auth/email-verification/request",
                "/auth/password-reset/request",
                "/auth/email-change/request",
            }:
                # sleep libère la boucle asynchrone pendant le complément de délai.
                # Une demande déjà plus lente n'attend pas davantage. Le transport
                # SMTP fonctionne après la réponse, hors de cette durée publique.
                await asyncio.sleep(max(0, 0.25 - (time.monotonic() - started)))
        return response

    @application.exception_handler(HTTPException)
    async def public_http_error(request: Request, error: HTTPException) -> JSONResponse:
        """Uniformiser les refus privés et du catalogue, sans changer les routes de santé.

        Les routes d'authentification produisent des codes publics structurés ;
        un refus du framework, tel qu'une méthode incorrecte, reçoit un texte
        générique. Les en-têtes utiles, notamment Retry-After, sont conservés.
        """
        content: dict[str, object]
        if is_private_path(request.url.path):
            detail = (
                error.detail
                if isinstance(error.detail, dict)
                else {
                    "code": "request_rejected",
                    "message": "La demande a été refusée.",
                }
            )
            content = {"error": detail}
        else:
            content = {"detail": error.detail}
        return JSONResponse(status_code=error.status_code, content=content, headers=error.headers)

    @application.exception_handler(RequestValidationError)
    async def public_validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        """Produire un 422 public sans sérialiser les valeurs de l'erreur Pydantic.

        error.errors peut contenir les entrées originales, même avec SecretStr.
        Seuls les noms de champs appartenant au contrat sont sélectionnés ; les
        mots de passe, liens, propriétés inconnues et détails des validateurs ne
        sont pas reproduits. OpenAPI annonce cette même enveloppe ErrorView.
        """
        if is_private_path(request.url.path):
            allowed = {
                "email",
                "password",
                "current_password",
                "display_name",
                "remember_me",
                "token",
                "terms_version_id",
                "accepted",
            }
            # Les erreurs métier ne recopient ni la saisie ni une propriété
            # inconnue. Un conflit de précision naît au niveau du modèle entier.
            care_request = is_care_path(request.url.path)
            reminder_request = is_reminder_path(request.url.path)
            if request.url.path.startswith("/admin/terms"):
                allowed = {
                    "version",
                    "content",
                    "change_summary",
                    "requires_acceptance",
                    "revision",
                    "terms_id",
                    "limit",
                    "offset",
                }
            elif reminder_request:
                allowed = {
                    "horse_id",
                    "reminder_id",
                    "care_type_id",
                    "due_date",
                    "automatic",
                    "frequency_interval",
                    "frequency_unit",
                    "offset",
                    "limit",
                    "month",
                    "undated",
                }
            elif care_request:
                allowed = {
                    "care_type_id",
                    "care_date",
                    "end_date",
                    "professional",
                    "product",
                    "notes",
                    "price",
                    "horse_id",
                    "care_id",
                    "q",
                    "offset",
                    "limit",
                    "year",
                    "month",
                }
            elif request.url.path.startswith("/horses"):
                allowed = {
                    "name",
                    "birth_date",
                    "birth_year",
                    "sex",
                    "breed",
                    "notes",
                    "photo",
                    "horse_id",
                    "q",
                    "offset",
                    "limit",
                }
            fields = sorted(
                {
                    str(item["loc"][-1])
                    for item in error.errors()
                    if item["loc"] and str(item["loc"][-1]) in allowed
                }
            )
            if (
                not care_request
                and not reminder_request
                and request.url.path.startswith("/horses")
                and any(item["loc"] == ("body",) for item in error.errors())
            ):
                fields = sorted(set(fields) | {"birth_date", "birth_year"})
            return JSONResponse(
                status_code=422,
                content={
                    "error": {
                        "code": "validation_error",
                        # Chaque étape possède ses propres champs : l'inscription
                        # ne demande plus de mot de passe. Les noms ci-dessous
                        # guident la correction sans annoncer une règle hors contexte.
                        "message": "Vérifiez les informations saisies dans le formulaire.",
                        "fields": fields,
                    }
                },
            )
        return JSONResponse(status_code=422, content={"detail": "Invalid request"})

    @application.exception_handler(SQLAlchemyError)
    async def public_database_error(request: Request, error: SQLAlchemyError) -> JSONResponse:
        """Transformer une panne SQLAlchemy en indisponibilité sans détail SQL.

        Une exception peut inclure requête, paramètres et secrets ; elle ne doit
        donc être ni convertie en texte ni intégrée au JSON retourné au navigateur.
        Le client reçoit un code de service indisponible et une réponse sans cache.
        """
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "code": "service_unavailable",
                    "message": "Le service est momentanément indisponible.",
                }
            },
            headers={"Cache-Control": "no-store"},
        )

    # Dernier middleware ajouté, premier exécuté : le refus précède notamment
    # la lecture JSON de FastAPI et les compteurs ou dépendances de session.
    application.add_middleware(RequestBodyLimitMiddleware)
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
