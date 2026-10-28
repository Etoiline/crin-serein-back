"""Borner les corps HTTP avant leur lecture JSON et toute dépendance applicative.

Le même plafond de 8 Mio est appliqué par Caddy. Il laisse passer une photo de
5 Mio encodée en base64 avec les champs de sa fiche. Le comptage des octets reçus
protège aussi les envois fragmentés ou accompagnés d'une longueur incorrecte.
"""

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024


class RequestBodyLimitMiddleware:
    """Conserver au plus le plafond autorisé avant de transmettre un corps complet."""

    def __init__(self, app: ASGIApp, max_body_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        """Fixer la borne par instance, indépendamment des informations du visiteur."""
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Retourner le contrat public même avant l'entrée dans les routes FastAPI."""
        response = JSONResponse(
            status_code=413,
            content={
                "error": {
                    "code": "request_too_large",
                    "message": "La demande est trop volumineuse.",
                }
            },
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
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
        buffered = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(buffered) + len(chunk) > self.max_body_bytes:
                await self.reject(scope, receive, send)
                return
            buffered.extend(chunk)
            if not message.get("more_body", False):
                break
        body = bytes(buffered)
        del buffered
        delivered = False

        async def replay() -> Message:
            """Laisser ensuite passer le signal de déconnexion du transport d'origine."""
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)
