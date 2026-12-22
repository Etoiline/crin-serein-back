"""Vérifier les pools autonomes et la capacité Argon2 sur des ressources éphémères.

Les barrières imposent les courses observées pendant l'audit. La base SQLite sur
fichier utilise de vrais pools bornés ; aucun secret ni serveur local n'est repris.

Les scénarios saturent volontairement les pools et le calcul des mots de passe, puis
vérifient leur libération. Un refus de capacité doit rester réessayable sans expirer le
navigateur ni consommer le lien de création du mot de passe.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Barrier, Event
from typing import cast
from unittest.mock import patch

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crin_serein.auth import security, services, session_services
from crin_serein.auth.models import AccountToken, AuthRateLimit
from crin_serein.auth.services import limit_ip
from crin_serein.core.config import Settings
from crin_serein.db.base import Base
from crin_serein.main import create_app
from tests.auth_support import (
    PASSWORD,
    Mailbox,
    csrf_headers,
    ensure_test_terms,
    login,
    post,
    register_verified,
)


def test_login_quotas_progress_when_request_pool_is_full(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un pool HTTP plein ne doit pas affamer les compteurs ni perdre les refus."""
    # Trois places suffisent pour reproduire le cycle d'attente, sans transformer
    # ce test de régression en test de débit sensible à la charge de la machine.
    parallel_requests = 3
    engine = create_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'quotas.sqlite').as_posix()}",
        connect_args={"check_same_thread": False},
        pool_size=parallel_requests,
        max_overflow=0,
        pool_timeout=0.3,
    )
    Base.metadata.create_all(engine)
    application = create_app(settings, engine)
    ready = Barrier(parallel_requests)
    counter_errors: list[str] = []
    original_counter = services.rate_allowed

    def observed_counter(
        target: Engine, scope: str, value: str, maximum: int, seconds: int, now: datetime
    ) -> bool:
        """Nommer une éventuelle panne dans l'assertion, sans recopier requête ni paramètres."""
        try:
            return original_counter(target, scope, value, maximum, seconds, now)
        except SQLAlchemyError as error:
            counter_errors.append(type(error).__name__)
            raise

    def synchronized_limit(
        request: Request, action: str, maximum: int, seconds: int, now: datetime
    ) -> None:
        """Retenir une connexion par requête avant le premier compteur autonome."""
        if action == "login":
            ready.wait(timeout=10)
        limit_ip(request, action, maximum, seconds, now)

    monkeypatch.setattr(session_services, "limit_ip", synchronized_limit)
    monkeypatch.setattr(session_services, "rate_allowed", observed_counter)
    monkeypatch.setattr(services, "rate_allowed", observed_counter)
    # Isoler le risque SQL : la mémoire Argon2 possède ses propres scénarios ci-dessous.
    monkeypatch.setattr(session_services, "verify_password", lambda value, encoded: False)
    try:
        with TestClient(application, headers={"Origin": settings.public_web_url}) as client:
            headers = csrf_headers(client)

            def attempt(index: int) -> tuple[int, str]:
                """Réutiliser le contexte anonyme avec une adresse inconnue différente."""
                response = client.post(
                    "/auth/login",
                    json={"email": f"absent-{index}@example.com", "password": "incorrect"},
                    headers=headers,
                )
                return response.status_code, response.json()["error"]["code"]

            with ThreadPoolExecutor(max_workers=parallel_requests) as workers:
                statuses = list(workers.map(attempt, range(parallel_requests)))
            unexpected = [
                result
                for result in statuses
                if result not in {(401, "invalid_credentials"), (503, "password_processing_busy")}
            ]
            assert not unexpected, (unexpected, counter_errors)
            assert client.get("/health/ready").status_code == 200
            counter_engine = cast(Engine, application.state.rate_limit_engine)
            assert counter_engine.pool is not engine.pool
            with Session(engine) as database:
                # Le refus de connexion ne doit pas annuler la transaction du quota.
                counter = database.get(AuthRateLimit, security.token_digest("login:ip:testclient"))
                assert counter is not None and counter.attempts == parallel_requests
                assert len(list(database.scalars(select(AuthRateLimit)))) == parallel_requests + 2
    finally:
        engine.dispose()


@pytest.mark.parametrize("operation", ["hash", "verify"])
def test_password_hashing_and_verification_share_one_nonblocking_slot(operation: str) -> None:
    """Un hachage exclut aussi une vérification, et réciproquement, sans bloquer le thread."""
    entered, release = Event(), Event()
    encoded = security.password_hasher.hash(PASSWORD)
    original_hash = security.password_hasher.hash
    original_verify = security.password_hasher.verify

    def paused(*args: object) -> str | bool:
        """Suspendre le calcul réservé avant d'effectuer un seul vrai travail Argon2."""
        entered.set()
        assert release.wait(timeout=5)
        return (
            original_hash(PASSWORD) if operation == "hash" else original_verify(encoded, PASSWORD)
        )

    def first() -> str | bool:
        """Passer par les mêmes entrées que les créations et connexions HTTP."""
        return (
            security.hash_password(PASSWORD)
            if operation == "hash"
            else security.verify_password(PASSWORD, encoded)
        )

    with (
        patch.object(type(security.password_hasher), operation, side_effect=paused),
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        pending = worker.submit(first)
        try:
            assert entered.wait(timeout=5)
            for additional in (
                lambda: security.hash_password(PASSWORD),
                lambda: security.verify_password(PASSWORD, encoded),
            ):
                with pytest.raises(HTTPException) as rejected:
                    additional()
                assert rejected.value.status_code == 503
                assert rejected.value.headers == {"Retry-After": "1"}
                assert cast(dict[str, object], rejected.value.detail)["code"] == (
                    "password_processing_busy"
                )
        finally:
            release.set()
        assert pending.result(timeout=5)
    assert security.verify_password(PASSWORD, encoded)


def test_password_capacity_is_released_after_errors() -> None:
    """Une erreur de calcul et une comparaison incorrecte ne doivent pas bloquer Argon2."""
    with patch.object(
        type(security.password_hasher), "hash", side_effect=RuntimeError("calcul refusé")
    ):
        with pytest.raises(RuntimeError):
            security.hash_password(PASSWORD)
    assert not security.verify_password(PASSWORD, "empreinte invalide")
    encoded = security.hash_password(PASSWORD)
    assert not security.verify_password("incorrect", encoded)
    assert security.verify_password(PASSWORD, encoded)


@pytest.mark.parametrize("registered", [False, True])
def test_busy_login_can_be_retried_without_expiring_the_browser(
    auth_client: TestClient, mailbox: Mailbox, registered: bool
) -> None:
    """Refuser avant la recherche du compte, sans perdre le contexte CSRF du navigateur."""
    if registered:
        register_verified(auth_client, mailbox)
    with (
        security.password_processing(),
        patch.object(
            session_services, "select", side_effect=AssertionError("Lecture de compte interdite")
        ),
    ):
        response = login(auth_client)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "password_processing_busy"
    assert response.headers["retry-after"] == "1"
    assert login(auth_client).status_code == (200 if registered else 401)


@pytest.mark.parametrize("purpose", ["verify_email", "reset_password"])
def test_busy_password_creation_does_not_consume_the_email_link(
    auth_client: TestClient, mailbox: Mailbox, database_engine: Engine, purpose: str
) -> None:
    """Le refus temporaire annule aussi la consommation préparée du lien personnel."""
    if purpose == "verify_email":
        ensure_test_terms(auth_client)
        assert (
            post(auth_client, "/auth/register", {"email": "laura@example.com"}).status_code == 202
        )
        path = "/auth/email-verification/confirm"
    else:
        register_verified(auth_client, mailbox)
        assert (
            post(
                auth_client, "/auth/password-reset/request", {"email": "laura@example.com"}
            ).status_code
            == 202
        )
        path = "/auth/password-reset/confirm"
    payload = {"token": mailbox.token(), "password": PASSWORD}
    with security.password_processing():
        refused = post(auth_client, path, payload)
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "password_processing_busy"
    with Session(database_engine) as database:
        token = database.scalar(
            select(AccountToken).where(
                AccountToken.token_hash == security.token_digest(payload["token"])
            )
        )
        assert token is not None and token.used_at is None
    assert post(auth_client, path, payload).status_code == 200
