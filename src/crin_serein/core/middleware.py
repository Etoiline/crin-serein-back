"""Installer les protections HTTP communes dans leur ordre d'exécution.

La configuration est capturée pour chaque application, sans lecture globale de .env.
Le contrôle du relais et les en-têtes privés entourent les routes ; la limite de corps
est ajoutée en dernier pour refuser les flux excessifs avant JSON, CSRF et accès SQL.
"""

import asyncio
import ipaddress
import secrets
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import RequestResponseEndpoint

from crin_serein.core.config import Settings
from crin_serein.core.http import RequestBodyLimitMiddleware
from crin_serein.core.http_paths import is_private_path


def configure_http_middleware(application: FastAPI, configuration: Settings) -> None:
    """Installer les protections liées à cette configuration avant le montage ASGI."""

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

    # Dernier ajouté, premier exécuté : le plafond précède les dépendances des routes.
    application.add_middleware(RequestBodyLimitMiddleware)
