"""Borner les corps HTTP avant leur lecture JSON et toute dépendance applicative.

Le même plafond de 8 Mio est appliqué par Caddy. Il laisse passer une photo de
5 Mio encodée en base64 avec les champs de sa fiche. Le comptage des octets reçus
protège aussi les envois fragmentés ou accompagnés d'une longueur incorrecte.
Un budget partagé et un délai total bornent aussi les envois simultanés ou lents.

La longueur annoncée permet un refus précoce, mais seul le comptage effectif couvre tous
les flux ASGI. Le budget mémoire reste réservé pendant la lecture et le traitement
applicatif, puis doit être libéré sur succès, erreur, délai ou déconnexion.
"""

import asyncio
from threading import Lock

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
MAX_BUFFERED_BODY_BYTES = 32 * 1024 * 1024
REQUEST_BODY_TIMEOUT_SECONDS = 30


class _BodyRejected(Exception):
    """Sortir de la lecture avant d'émettre un refus hors de son délai maximal."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(status_code)


class RequestBodyLimitMiddleware:
    """Conserver au plus le plafond autorisé avant de transmettre un corps complet."""

    def __init__(
        self,
        app: ASGIApp,
        max_body_bytes: int = MAX_REQUEST_BODY_BYTES,
        max_buffered_bytes: int = MAX_BUFFERED_BODY_BYTES,
        body_timeout_seconds: float = REQUEST_BODY_TIMEOUT_SECONDS,
    ) -> None:
        """Partager le budget entre requêtes, y compris depuis plusieurs boucles ASGI."""
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.max_buffered_bytes = max_buffered_bytes
        self.body_timeout_seconds = body_timeout_seconds
        self._budget_lock = Lock()
        self._buffered_bytes = 0

    def reserve(self, size: int) -> bool:
        """Refuser immédiatement une allocation qui dépasserait le budget du processus."""
        with self._budget_lock:
            if self._buffered_bytes + size > self.max_buffered_bytes:
                return False
            self._buffered_bytes += size
            return True

    async def reject(
        self, scope: Scope, receive: Receive, send: Send, status_code: int = 413
    ) -> None:
        """Retourner le contrat public même avant l'entrée dans les routes FastAPI."""
        code, message = {
            408: ("request_body_timeout", "L'envoi de la demande a pris trop de temps."),
            413: ("request_too_large", "La demande est trop volumineuse."),
            503: ("request_processing_busy", "Le service est occupé. Réessayez dans un instant."),
        }[status_code]
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        if status_code == 503:
            headers["Retry-After"] = "1"
        response = JSONResponse(
            status_code=status_code,
            content={"error": {"code": code, "message": message}},
            headers=headers,
        )
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Refuser avant allocation excessive, puis rejouer le corps borné une seule fois."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    announced = int(value)
                except ValueError:
                    # Le serveur HTTP contrôle le format ; le comptage réel reste
                    # obligatoire même si une autre entrée ASGI ne le fait pas.
                    continue
                if announced > self.max_body_bytes:
                    await self.reject(scope, receive, send)
                    return
        reserved = 0
        try:
            buffered = bytearray()
            try:
                # Un délai total, plutôt qu'un délai renouvelé par fragment,
                # empêche un envoi goutte à goutte de conserver le budget indéfiniment.
                async with asyncio.timeout(self.body_timeout_seconds):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        if reserved + len(chunk) > self.max_body_bytes:
                            raise _BodyRejected(413)
                        if not self.reserve(len(chunk)):
                            raise _BodyRejected(503)
                        reserved += len(chunk)
                        buffered.extend(chunk)
                        if not message.get("more_body", False):
                            break
            except TimeoutError:
                await self.reject(scope, receive, send, 408)
                return
            except _BodyRejected as error:
                await self.reject(scope, receive, send, error.status_code)
                return
            body = bytes(buffered)
            del buffered
            delivered = False

            async def replay() -> Message:
                """Laisser ensuite passer la déconnexion du transport d'origine."""
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            # Le corps reste référencé pendant le traitement JSON et la réponse :
            # rendre le budget dès sa lecture autoriserait à nouveau son cumul.
            await self.app(scope, replay, send)
        finally:
            with self._budget_lock:
                self._buffered_bytes -= reserved
