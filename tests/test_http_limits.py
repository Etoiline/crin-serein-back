"""Vérifier le refus des corps excessifs avant JSON, SQL ou authentification."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from crin_serein.core.http import MAX_REQUEST_BODY_BYTES, RequestBodyLimitMiddleware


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
