"""Vérifier le refus des corps excessifs avant JSON, SQL ou authentification.

Les échanges ASGI construits à la main couvrent les flux fragmentés et les longueurs
annoncées trompeuses. Les refus, déconnexions et dépassements de délai doivent libérer
le budget partagé avant d'accepter d'autres demandes.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from crin_serein.core.http import MAX_REQUEST_BODY_BYTES, RequestBodyLimitMiddleware


async def exchange(middleware: RequestBodyLimitMiddleware, receive: Receive) -> list[Message]:
    """Capturer un échange pour exercer plusieurs demandes sur le même budget."""
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    await middleware({"type": "http", "headers": []}, receive, send)
    return sent


def completed_body(body: bytes) -> Receive:
    """Fournir un corps complet puis la déconnexion du transport simulé."""
    delivered = False

    async def receive() -> Message:
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def send_chunks(
    chunks: list[bytes], headers: list[tuple[bytes, bytes]]
) -> tuple[list[Message], bytes, int]:
    """Simuler le transport ASGI pour contrôler les octets lus avant l'application."""
    sent: list[Message] = []
    delivered = bytearray()
    received = 0

    async def receive() -> Message:
        """Fournir les fragments, puis signaler la fin de la connexion."""
        nonlocal received
        if received >= len(chunks):
            return {"type": "http.disconnect"}
        chunk = chunks[received]
        received += 1
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": received < len(chunks),
        }

    async def send(message: Message) -> None:
        """Capturer le statut et les en-têtes réellement émis."""
        sent.append(message)

    async def downstream(scope: Scope, incoming: Receive, outgoing: Send) -> None:
        """Lire uniquement ce qui est effectivement transmis à l'application."""
        message = await incoming()
        delivered.extend(message.get("body", b""))
        await Response(status_code=204)(scope, incoming, outgoing)

    middleware = RequestBodyLimitMiddleware(downstream, max_body_bytes=8)
    asyncio.run(middleware({"type": "http", "headers": headers}, receive, send))
    return sent, bytes(delivered), received


def test_announced_oversize_is_rejected_without_reading() -> None:
    """Un Content-Length déjà excessif ne déclenche aucune lecture du transport."""
    sent, delivered, received = send_chunks([b"ignored"], [(b"content-length", b"9")])
    assert sent[0]["status"] == 413
    assert delivered == b""
    assert received == 0
    assert (b"cache-control", b"no-store") in sent[0]["headers"]


@pytest.mark.parametrize(
    "headers",
    [[], [(b"content-length", b"1")], [(b"transfer-encoding", b"chunked")]],
    ids=["missing-length", "false-length", "chunked"],
)
def test_streamed_oversize_stops_before_the_application(
    headers: list[tuple[bytes, bytes]],
) -> None:
    """La borne réelle arrête le flux dès son dépassement, malgré un en-tête trompeur."""
    sent, delivered, received = send_chunks([b"1234", b"5678", b"9", b"unread"], headers)
    assert sent[0]["status"] == 413
    assert delivered == b""
    assert received == 3


def test_exact_limit_is_replayed_without_losing_fragments() -> None:
    """Une taille exactement autorisée conserve aussi les fragments vides du transport."""
    sent, delivered, received = send_chunks([b"123", b"", b"45678"], [])
    assert sent[0]["status"] == 204
    assert delivered == b"12345678"
    assert received == 3


def test_disconnected_request_does_not_reach_application() -> None:
    """Une connexion interrompue avant la fin n'engendre aucune opération métier."""
    sent, delivered, received = send_chunks([], [])
    assert sent == []
    assert delivered == b""
    assert received == 0


def test_lifespan_passes_through_without_reading_a_body() -> None:
    """Le démarrage et l'arrêt ASGI conservent leurs canaux d'origine."""
    visited: list[str] = []

    async def receive() -> Message:
        """Refuser toute lecture que le middleware tenterait sur ce canal."""
        raise AssertionError("Aucun corps HTTP sur le canal lifespan")

    async def send(message: Message) -> None:
        """Ne rien émettre dans cette vérification du passage direct."""

    async def downstream(scope: Scope, incoming: Receive, outgoing: Send) -> None:
        """Vérifier que les fonctions de transport sont transmises sans remplacement."""
        assert incoming is receive and outgoing is send
        visited.append(scope["type"])

    asyncio.run(RequestBodyLimitMiddleware(downstream)({"type": "lifespan"}, receive, send))
    assert visited == ["lifespan"]


def test_api_rejects_before_json_csrf_and_database(
    client: TestClient, database_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un JSON invalide et excessif donne 413 avant les dépendances ou le parseur."""

    def forbidden_connection() -> None:
        """Échouer si une dépendance SQL est appelée avant le refus de taille."""
        raise AssertionError("La base ne doit pas être consultée")

    monkeypatch.setattr(database_engine, "connect", forbidden_connection)
    response = client.post(
        "/auth/login",
        content=b"{" * (MAX_REQUEST_BODY_BYTES + 1),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_body_budget_is_shared_during_reading_and_application_processing() -> None:
    """Refuser le cumul excessif, laisser passer les petits corps et libérer après réponse."""

    async def scenario() -> None:
        reading, processing = asyncio.Event(), asyncio.Event()
        finish_reading, finish_processing = asyncio.Event(), asyncio.Event()
        fragments = 0

        async def incomplete() -> Message:
            """Retenir six octets, puis terminer à huit seulement sur signal."""
            nonlocal fragments
            fragments += 1
            if fragments == 1:
                return {"type": "http.request", "body": b"123456", "more_body": True}
            reading.set()
            await finish_reading.wait()
            return {"type": "http.request", "body": b"78", "more_body": False}

        async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
            """Conserver aussi le corps complet pendant une réponse différée."""
            message = await receive()
            if message.get("body") == b"12345678":
                processing.set()
                await finish_processing.wait()
            await Response(status_code=204)(scope, receive, send)

        middleware = RequestBodyLimitMiddleware(downstream, max_body_bytes=8, max_buffered_bytes=8)
        first = asyncio.create_task(exchange(middleware, incomplete))
        try:
            await asyncio.wait_for(reading.wait(), 5)
            # Une petite demande utilise les deux octets encore disponibles.
            assert (await exchange(middleware, completed_body(b"ok")))[0]["status"] == 204
            refused = await exchange(middleware, completed_body(b"abc"))
            assert refused[0]["status"] == 503
            assert (b"retry-after", b"1") in refused[0]["headers"]
            assert b"request_processing_busy" in refused[1]["body"]
            # Une lecture sans corps ne consomme aucun budget réservé aux envois.
            assert (await exchange(middleware, completed_body(b"")))[0]["status"] == 204
            finish_reading.set()
            await asyncio.wait_for(processing.wait(), 5)
            assert (await exchange(middleware, completed_body(b"x")))[0]["status"] == 503
        finally:
            finish_reading.set()
            finish_processing.set()
            assert (await first)[0]["status"] == 204
        assert (await exchange(middleware, completed_body(b"12345678")))[0]["status"] == 204

    asyncio.run(scenario())


@pytest.mark.parametrize("drip", [False, True], ids=["stalled", "drip"])
def test_total_upload_timeout_releases_the_body_budget(drip: bool) -> None:
    """Les petits fragments ne renouvellent pas le délai ; une reprise reste possible."""

    async def scenario() -> None:
        fragments = 0

        async def slow() -> Message:
            nonlocal fragments
            if fragments:
                if drip:
                    await asyncio.sleep(0.01)
                else:
                    await asyncio.Event().wait()
            fragments += 1
            return {"type": "http.request", "body": b"x", "more_body": True}

        async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
            await Response(status_code=204)(scope, receive, send)

        middleware = RequestBodyLimitMiddleware(
            downstream, max_body_bytes=8, max_buffered_bytes=8, body_timeout_seconds=0.025
        )
        refused = await exchange(middleware, slow)
        assert refused[0]["status"] == 408
        assert b"request_body_timeout" in refused[1]["body"]
        assert (await exchange(middleware, completed_body(b"12345678")))[0]["status"] == 204

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["disconnect", "oversize", "cancel", "application"])
def test_failed_requests_always_release_the_shared_budget(failure: str) -> None:
    """Une déconnexion, une erreur ou une annulation ne réserve jamais des octets perdus."""

    async def scenario() -> None:
        ready = asyncio.Event()
        fragments = 0
        fail_application = failure == "application"

        async def receive() -> Message:
            nonlocal fragments
            fragments += 1
            if fragments == 1:
                return {
                    "type": "http.request",
                    "body": b"12345678",
                    "more_body": failure != "application",
                }
            ready.set()
            if failure == "cancel":
                await asyncio.Event().wait()
            if failure == "oversize":
                return {"type": "http.request", "body": b"9", "more_body": False}
            return {"type": "http.disconnect"}

        async def downstream(scope: Scope, incoming: Receive, send: Send) -> None:
            if fail_application:
                raise RuntimeError("Échec applicatif simulé")
            await Response(status_code=204)(scope, incoming, send)

        middleware = RequestBodyLimitMiddleware(downstream, max_body_bytes=8, max_buffered_bytes=8)
        request = asyncio.create_task(exchange(middleware, receive))
        if failure == "cancel":
            await asyncio.wait_for(ready.wait(), 5)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        elif failure == "application":
            with pytest.raises(RuntimeError, match="Échec applicatif simulé"):
                await request
        else:
            sent = await request
            if failure == "oversize":
                assert sent[0]["status"] == 413
            else:
                assert sent == []
        fail_application = False
        assert (await exchange(middleware, completed_body(b"12345678")))[0]["status"] == 204

    asyncio.run(scenario())
