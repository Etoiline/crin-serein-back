"""Borner le coût SQL des lectures privées à travers les vraies routes HTTP.

Les comptes et leurs accords CGU sont créés par les parcours existants. Le comptage
commence après la connexion : il couvre authentification, activité, contrôle contractuel
et données métier. Les événements ne conservent que les verbes SQL, jamais les paramètres.
Le renouvellement d'activité est aussi vérifié lorsque les écritures arrivent dans
le désordre ou lorsqu'une révocation est confirmée entre la lecture et l'écriture.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, create_engine, event, select, update
from sqlalchemy.engine import ExecutionContext
from sqlalchemy.orm import Session

from crin_serein.auth.models import AuthSession
from crin_serein.auth.security import as_utc, now_utc
from crin_serein.core.config import Settings
from crin_serein.db.base import Base
from crin_serein.main import create_app
from scripts.set_user_role import set_user_role
from tests.auth_support import Mailbox, login, register_verified


@contextmanager
def sql_operations(engine: Engine) -> Iterator[list[str]]:
    """Compter les instructions du seul échange observé et retirer toujours l'écouteur."""
    operations: list[str] = []

    def observe(
        connection: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        """Nommer l'opération sans enregistrer le texte SQL ni les valeurs du compte."""
        operations.append(statement.split(None, 1)[0].upper())

    event.listen(engine, "before_cursor_execute", observe)
    try:
        yield operations
    finally:
        event.remove(engine, "before_cursor_execute", observe)


@pytest.mark.parametrize(
    ("path", "maximum"),
    [("/horses", 5), ("/auth/me", 3), ("/admin/users", 5)],
)
def test_private_reads_have_a_bounded_sql_budget(
    auth_client: TestClient,
    mailbox: Mailbox,
    database_engine: Engine,
    path: str,
    maximum: int,
) -> None:
    """Limiter les allers-retours d'une lecture complète, y compris avec des CGU publiées."""
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    if path.startswith("/admin/"):
        set_user_role(database_engine, "laura@example.com", "admin")

    with sql_operations(database_engine) as operations:
        response = auth_client.get(path)

    assert response.status_code == 200
    assert operations.count("UPDATE") == 1, "L'activité doit toujours être confirmée en base."
    assert len(operations) <= maximum, (len(operations), maximum, operations)


def test_private_read_activity_is_persisted_without_extending_absolute_expiration(
    auth_client: TestClient,
    mailbox: Mailbox,
    database_engine: Engine,
    settings: Settings,
) -> None:
    """Exposer les nouvelles échéances depuis l'objet conservé et confirmer leur stockage."""
    register_verified(auth_client, mailbox)
    initial = login(auth_client).json()
    owner_id = UUID(initial["user"]["id"])
    absolute = datetime.fromisoformat(initial["expires_at"])
    advanced = now_utc() + timedelta(minutes=5)

    with patch("crin_serein.auth.dependencies.now_utc", return_value=advanced):
        response = auth_client.get("/auth/me")

    assert response.status_code == 200
    current = response.json()
    assert datetime.fromisoformat(current["expires_at"]) == absolute
    assert datetime.fromisoformat(current["idle_expires_at"]) == min(
        advanced + timedelta(seconds=settings.auth_idle_seconds), absolute
    )
    with Session(database_engine) as database:
        stored = database.scalar(select(AuthSession).where(AuthSession.user_id == owner_id))
        assert stored is not None
        assert as_utc(stored.last_seen_at) == advanced
        assert as_utc(stored.expires_at) == absolute


@pytest.mark.parametrize("remember", [False, True])
def test_private_read_activity_keeps_the_latest_instant(
    auth_client: TestClient,
    mailbox: Mailbox,
    database_engine: Engine,
    settings: Settings,
    remember: bool,
) -> None:
    """Une demande datée plus tôt ne raccourcit ni l'activité ni l'échéance exposée."""
    register_verified(auth_client, mailbox)
    initial = login(auth_client, remember=remember).json()
    absolute = datetime.fromisoformat(initial["expires_at"])
    idle_seconds = settings.auth_remember_idle_seconds if remember else settings.auth_idle_seconds
    latest = now_utc() + timedelta(minutes=5)
    deadline = min(latest + timedelta(seconds=idle_seconds), absolute)

    # Exercer aussi une demande datant exactement de l'activité déjà confirmée.
    for instant in (latest, latest, latest - timedelta(minutes=2)):
        with (
            patch("crin_serein.auth.dependencies.now_utc", return_value=instant),
            sql_operations(database_engine) as operations,
        ):
            response = auth_client.get("/auth/me")
        assert response.status_code == 200
        assert datetime.fromisoformat(response.json()["idle_expires_at"]) == deadline
        assert datetime.fromisoformat(response.json()["expires_at"]) == absolute
        assert operations.count("UPDATE") == 1 and len(operations) <= 3

    with Session(database_engine) as database:
        stored = database.scalar(
            select(AuthSession).where(AuthSession.user_id == UUID(initial["user"]["id"]))
        )
        assert stored is not None and as_utc(stored.last_seen_at) == latest
        assert as_utc(stored.expires_at) == absolute


def test_revocation_after_identity_read_prevents_activity_renewal(
    settings: Settings, tmp_path: Path
) -> None:
    """Confirmer une révocation sur une seconde connexion avant le renouvellement en cours.

    La base sur fichier donne des connexions indépendantes. L'événement impose l'ordre
    des écritures sans délai aléatoire : la lecture a fini, puis la révocation est commitée,
    puis le premier appel tente son UPDATE conditionnel. Son ancien objet ne doit pas
    suffire à autoriser la lecture ou à prolonger l'activité.
    """
    engine = create_engine(
        f"sqlite+pysqlite:///{(tmp_path / 'private-reads.sqlite').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    mailbox = Mailbox()
    revoked = False
    try:
        with TestClient(
            create_app(settings, engine, mailbox), headers={"Origin": settings.public_web_url}
        ) as client:
            register_verified(client, mailbox)
            identity = login(client).json()
            owner_id = UUID(identity["user"]["id"])
            with Session(engine) as database:
                previous = database.scalar(
                    select(AuthSession).where(AuthSession.user_id == owner_id)
                )
                assert previous is not None
                last_seen = as_utc(previous.last_seen_at)

            def revoke_before_touch(
                connection: Connection,
                cursor: Any,
                statement: str,
                parameters: Any,
                context: ExecutionContext,
                executemany: bool,
            ) -> None:
                """Valider le refus après une vraie écriture indépendante, pas un objet modifié."""
                nonlocal revoked
                if revoked or not statement.startswith("UPDATE auth_sessions SET last_seen_at"):
                    return
                revoked = True
                with Session(engine) as revocation:
                    revocation.execute(
                        update(AuthSession)
                        .where(AuthSession.user_id == owner_id)
                        .values(revoked_at=now_utc())
                    )
                    revocation.commit()

            event.listen(engine, "before_cursor_execute", revoke_before_touch)
            try:
                response = client.get("/auth/me")
            finally:
                event.remove(engine, "before_cursor_execute", revoke_before_touch)

            assert revoked
            assert response.status_code == 401
            with Session(engine) as database:
                stored = database.scalar(select(AuthSession).where(AuthSession.user_id == owner_id))
                assert stored is not None and stored.revoked_at is not None
                assert as_utc(stored.last_seen_at) == last_seen
    finally:
        engine.dispose()
