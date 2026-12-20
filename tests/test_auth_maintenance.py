"""Vérifier que les purges techniques restent bornées et séparées des routes HTTP.

Les mêmes groupes fictifs servent à vérifier les lots SQLite et les verrous
PostgreSQL. Les scénarios HTTP utilisent les vrais contrôles de session et de lien.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, create_engine, event, select, update
from sqlalchemy.orm import Session

from crin_serein.auth.maintenance import purge_authentication_records
from crin_serein.auth.models import AccountToken, AuthSession, EmailChangeRequest, User
from crin_serein.auth.security import now_utc, token_digest
from crin_serein.core.config import Settings
from crin_serein.db.base import Base
from crin_serein.main import create_app
from tests.auth_support import (
    OTHER_PASSWORD,
    Mailbox,
    login,
    post,
    register_verified,
    request_change,
)


@dataclass(frozen=True)
class CleanupGroup:
    """Repérer les lignes d'une seule catégorie fictive et leur état d'éligibilité."""

    model: type[AuthSession | AccountToken | EmailChangeRequest]
    obsolete: bool
    ids: tuple[UUID, ...]


def prepare_cleanup_rows(engine: Engine, instant: datetime) -> tuple[UUID, list[CleanupGroup]]:
    """Insérer trois lignes par catégorie éligible, puis des témoins à préserver."""
    owner_id = uuid4()
    email = f"maintenance-{owner_id}@example.com"
    created = instant - timedelta(days=2)
    future = instant + timedelta(days=1)
    expired = [instant - timedelta(seconds=seconds) for seconds in (2, 1, 0)]

    def session_row(
        expires_at: datetime,
        revoked_at: datetime | None = None,
        *,
        anonymous: bool = False,
        idle_expired: bool = False,
    ) -> AuthSession:
        identifier = uuid4()
        latest = min(instant, expires_at) - timedelta(seconds=1)
        return AuthSession(
            id=identifier,
            user_id=None if anonymous else owner_id,
            token_hash=token_digest(f"session:{identifier}"),
            csrf_token="c" * 43,
            idle_seconds=3600,
            created_at=created,
            last_seen_at=latest - timedelta(hours=2) if idle_expired else latest,
            expires_at=expires_at,
            revoked_at=revoked_at,
        )

    def token_row(expires_at: datetime, purpose: str, *, used: bool = False) -> AccountToken:
        identifier = uuid4()
        return AccountToken(
            id=identifier,
            user_id=owner_id,
            purpose=purpose,
            token_hash=token_digest(f"token:{identifier}"),
            created_at=created,
            expires_at=expires_at,
            used_at=created + timedelta(seconds=1) if used else None,
        )

    def change_row(
        expires_at: datetime, *, completed: bool = False, cancelled: bool = False
    ) -> EmailChangeRequest:
        identifier = uuid4()
        return EmailChangeRequest(
            id=identifier,
            user_id=owner_id,
            old_email=email,
            new_email=f"change-{identifier}@example.com",
            old_token_hash=token_digest(f"change-old:{identifier}"),
            new_token_hash=token_digest(f"change-new:{identifier}"),
            created_at=created,
            expires_at=expires_at,
            completed_at=created + timedelta(seconds=1) if completed else None,
            cancelled_at=created + timedelta(seconds=1) if cancelled else None,
        )

    records: list[tuple[bool, list[AuthSession | AccountToken | EmailChangeRequest]]] = [
        (True, [session_row(date, anonymous=index == 0) for index, date in enumerate(expired)]),
        (True, [session_row(future, revoked_at=date) for date in expired]),
        (False, [session_row(future), session_row(future, idle_expired=True)]),
        (
            True,
            [
                token_row(expired[0], "verify_email"),
                token_row(expired[1], "reset_password", used=True),
                token_row(expired[2], "reset_password"),
            ],
        ),
        (
            False,
            [token_row(future, "verify_email"), token_row(future, "reset_password", used=True)],
        ),
        (
            True,
            [
                change_row(expired[0]),
                change_row(expired[1], completed=True),
                change_row(expired[2], cancelled=True),
            ],
        ),
        (
            False,
            [
                change_row(future),
                change_row(future, cancelled=True),
                change_row(future, completed=True),
            ],
        ),
    ]
    with Session(engine) as database, database.begin():
        database.add(User(id=owner_id, email=email, created_at=created))
        database.flush()
        groups = []
        for obsolete, rows in records:
            database.add_all(rows)
            groups.append(CleanupGroup(type(rows[0]), obsolete, tuple(row.id for row in rows)))
    return owner_id, groups


def remaining_rows(database: Session, group: CleanupGroup) -> set[UUID]:
    """Lire les identifiants encore présents sans déréférencer les secrets des accès."""
    return set(database.scalars(select(group.model.id).where(group.model.id.in_(group.ids))))


def test_authentication_cleanup_bounds_each_category_and_preserves_valid_rows(
    database_engine: Engine,
) -> None:
    """Les quatre lots avancent ensemble, y compris les expirations à l'instant exact."""
    instant = now_utc()
    _, groups = prepare_cleanup_rows(database_engine, instant)

    assert purge_authentication_records(database_engine, 2, instant) == 8
    with Session(database_engine) as database:
        for group in groups:
            assert remaining_rows(database, group) == set(
                group.ids[2:] if group.obsolete else group.ids
            )
    assert purge_authentication_records(database_engine, 2, instant) == 4
    assert purge_authentication_records(database_engine, 2, instant) == 0
    with Session(database_engine) as database:
        for group in groups:
            assert remaining_rows(database, group) == (set() if group.obsolete else set(group.ids))


@pytest.mark.parametrize("batch_size", [0, -1])
def test_authentication_cleanup_rejects_an_unbounded_batch(
    database_engine: Engine, batch_size: int
) -> None:
    """Une limite de lot invalide ne doit jamais provoquer de suppression globale."""
    with pytest.raises(ValueError):
        purge_authentication_records(database_engine, batch_size)


def test_authentication_requests_leave_cleanup_to_maintenance(
    auth_client: TestClient,
    mailbox: Mailbox,
    settings: Settings,
    database_engine: Engine,
) -> None:
    """Créer des accès et liens sans purger les autres comptes ni réutiliser une preuve périmée."""
    _, groups = prepare_cleanup_rows(database_engine, now_utc())
    deletes: list[str] = []

    def observe(_connection: Connection, _cursor: object, statement: str, *_args: object) -> None:
        if statement.startswith("DELETE"):
            deletes.append(statement.split()[2])

    event.listen(database_engine, "before_cursor_execute", observe)
    try:
        register_verified(auth_client, mailbox)
        assert login(auth_client).status_code == 200
        revoked_cookie = auth_client.cookies[settings.auth_cookie_name]
        assert login(auth_client).status_code == 200
        # Une autre requête du même navigateur ne peut plus utiliser son ancien cookie.
        other = TestClient(auth_client.app)
        try:
            other.cookies.set(settings.auth_cookie_name, revoked_cookie)
            assert other.get("/auth/me").status_code == 401
        finally:
            other.close()

        reset_payload = {"email": "laura@example.com"}
        assert post(auth_client, "/auth/password-reset/request", reset_payload).status_code == 202
        reset = mailbox.token()
        old_proof, _ = request_change(auth_client, mailbox)
        with Session(database_engine) as database, database.begin():
            token = database.scalar(
                select(AccountToken).where(AccountToken.token_hash == token_digest(reset))
            )
            change = database.scalar(
                select(EmailChangeRequest).where(
                    EmailChangeRequest.old_token_hash == token_digest(old_proof)
                )
            )
            assert token is not None and change is not None
            token_id, change_id = token.id, change.id
            token.expires_at = change.expires_at = now_utc()

        assert post(auth_client, "/auth/password-reset/request", reset_payload).status_code == 202
        request_change(auth_client, mailbox, "suivante@example.com")
        assert (
            post(auth_client, "/auth/email-change/confirm", {"token": old_proof}).status_code == 400
        )
        assert (
            post(
                auth_client,
                "/auth/password-reset/confirm",
                {"token": reset, "password": OTHER_PASSWORD},
            ).status_code
            == 400
        )
    finally:
        event.remove(database_engine, "before_cursor_execute", observe)

    assert not deletes
    with Session(database_engine) as database:
        for group in groups:
            assert remaining_rows(database, group) == set(group.ids)
        previous = database.scalar(
            select(AuthSession).where(AuthSession.token_hash == token_digest(revoked_cookie))
        )
        token = database.get(AccountToken, token_id)
        change = database.get(EmailChangeRequest, change_id)
        assert previous is not None and previous.revoked_at is not None
        assert token is not None and token.used_at is None
        assert (
            change is not None and change.cancelled_at is None and change.old_confirmed_at is None
        )


def test_logout_can_finish_if_its_session_is_purged(tmp_path: Path, settings: Settings) -> None:
    """Reproduire une révocation confirmée et purgée après le contrôle CSRF du logout."""
    engine = create_engine(f"sqlite+pysqlite:///{(tmp_path / 'auth-cleanup.sqlite').as_posix()}")
    Base.metadata.create_all(engine)
    mailbox = Mailbox()
    purged = False
    try:
        with TestClient(
            create_app(settings, engine, mailbox), headers={"Origin": settings.public_web_url}
        ) as client:
            register_verified(client, mailbox)
            assert login(client).status_code == 200
            raw = client.cookies[settings.auth_cookie_name]
            with Session(engine) as database:
                current = database.scalar(
                    select(AuthSession).where(AuthSession.token_hash == token_digest(raw))
                )
                assert current is not None
                session_id = current.id

            def cleanup_before_logout(
                _connection: Connection, _cursor: object, statement: str, *_args: object
            ) -> None:
                nonlocal purged
                if purged or not statement.startswith("UPDATE auth_sessions SET revoked_at"):
                    return
                purged = True
                instant = now_utc()
                with Session(engine) as concurrent, concurrent.begin():
                    concurrent.execute(
                        update(AuthSession)
                        .where(AuthSession.id == session_id)
                        .values(revoked_at=instant)
                    )
                assert purge_authentication_records(engine, 10, instant) >= 1

            event.listen(engine, "before_cursor_execute", cleanup_before_logout)
            try:
                assert post(client, "/auth/logout", {}).status_code == 204
            finally:
                event.remove(engine, "before_cursor_execute", cleanup_before_logout)
            assert purged and settings.auth_cookie_name not in client.cookies
            assert client.get("/auth/me").status_code == 401
            with Session(engine) as database:
                assert database.get(AuthSession, session_id) is None
    finally:
        engine.dispose()
