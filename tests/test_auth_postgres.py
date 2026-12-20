"""Exercer le schéma migré et les écritures simultanées sur PostgreSQL réel.

Le marqueur postgres et POSTGRES_SECURITY_TESTS réservent ces scénarios au service
database-tests. Les comptes portent un UUID propre au scénario, le transport email
est fictif et les parcours utilisent le rôle API limité. Les finally retirent
seulement les lignes créées par le test ; aucune table ni donnée existante n'est purgée.

Les primitives de synchronisation forcent les entrelacements de transactions que le
moteur en mémoire ne reproduit pas. Les assertions portent sur la consommation unique
des preuves et la cohérence des changements confirmés sous concurrence.
"""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, create_engine, delete, event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crin_serein.api import account_security
from crin_serein.auth import dependencies, session_services
from crin_serein.auth.maintenance import purge_authentication_records, purge_expired_rate_limits
from crin_serein.auth.models import AuthRateLimit, AuthSession, User
from crin_serein.auth.security import hash_password, now_utc, token_digest, verify_password
from crin_serein.auth.services import rate_allowed, revoke_account_access
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine, create_rate_limit_engine
from crin_serein.main import create_app
from tests.auth_support import (
    OTHER_PASSWORD,
    PASSWORD,
    Mailbox,
    csrf_headers,
    login,
    post,
    register_verified,
    request_change,
)
from tests.test_auth_maintenance import prepare_cleanup_rows, remaining_rows

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1",
        reason="Lancer database-tests pour PostgreSQL",
    ),
]


def test_quota_cleanup_skips_locked_counters_and_revisits_them(pg_engine: Engine) -> None:
    """Un compteur retenu par une autre transaction n'empêche pas de purger son voisin."""
    # Une borne ancienne isole ces lignes des compteurs courants des autres tests.
    now = datetime(1970, 1, 1, tzinfo=UTC)
    label = uuid4().hex
    locked_key, free_key, live_key = [
        token_digest(f"cleanup:{label}:{index}") for index in range(3)
    ]
    keys = [locked_key, free_key, live_key]

    def bound_lock_wait(connection: Connection) -> None:
        """Faire échouer rapidement le scénario si SKIP LOCKED venait à disparaître."""
        connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")

    event.listen(pg_engine, "begin", bound_lock_wait)
    try:
        with Session(pg_engine) as database, database.begin():
            database.add_all(
                [
                    AuthRateLimit(
                        key=locked_key, attempts=1, expires_at=now - timedelta(seconds=2)
                    ),
                    AuthRateLimit(key=free_key, attempts=1, expires_at=now - timedelta(seconds=1)),
                    AuthRateLimit(key=live_key, attempts=1, expires_at=now + timedelta(seconds=1)),
                ]
            )
        with Session(pg_engine) as owner:
            owner.execute(
                select(AuthRateLimit).where(AuthRateLimit.key == locked_key).with_for_update()
            ).scalar_one()
            assert purge_expired_rate_limits(pg_engine, 2, now) == 1
            assert owner.get(AuthRateLimit, locked_key) is not None
            assert owner.get(AuthRateLimit, free_key) is None
        # La fermeture de la première transaction libère le compteur resté expiré.
        assert purge_expired_rate_limits(pg_engine, 2, now) == 1
        assert purge_expired_rate_limits(pg_engine, 2, now) == 0
        with Session(pg_engine) as database:
            assert database.get(AuthRateLimit, live_key) is not None
    finally:
        event.remove(pg_engine, "begin", bound_lock_wait)
        with Session(pg_engine) as database, database.begin():
            database.execute(delete(AuthRateLimit).where(AuthRateLimit.key.in_(keys)))


def test_authentication_cleanup_skips_locked_rows_in_each_category(pg_engine: Engine) -> None:
    """Retirer les autres lignes des quatre lots pendant que les premières sont verrouillées."""
    # La date ancienne réserve la purge aux données fictives de ce scénario.
    instant = datetime(1970, 1, 1, tzinfo=UTC)
    owner_id, groups = prepare_cleanup_rows(pg_engine, instant)

    def bound_lock_wait(connection: Connection) -> None:
        """Faire échouer rapidement le scénario si la sélection attendait un verrou."""
        connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")

    event.listen(pg_engine, "begin", bound_lock_wait)
    try:
        with Session(pg_engine) as locker:
            for group in groups:
                if group.obsolete:
                    locker.execute(
                        select(group.model.id)
                        .where(group.model.id == group.ids[0])
                        .with_for_update()
                    ).scalar_one()
            assert purge_authentication_records(pg_engine, 2, instant) == 8
            for group in groups:
                assert remaining_rows(locker, group) == set(
                    group.ids[:1] if group.obsolete else group.ids
                )
        assert purge_authentication_records(pg_engine, 2, instant) == 4
        assert purge_authentication_records(pg_engine, 2, instant) == 0
        with Session(pg_engine) as database:
            for group in groups:
                assert remaining_rows(database, group) == (
                    set() if group.obsolete else set(group.ids)
                )
    finally:
        event.remove(pg_engine, "begin", bound_lock_wait)
        # Le groupe des sessions contient aussi une session anonyme, indépendante du compte.
        session_ids = [
            identifier for group in groups if group.model is AuthSession for identifier in group.ids
        ]
        with Session(pg_engine) as database, database.begin():
            database.execute(delete(AuthSession).where(AuthSession.id.in_(session_ids)))
            database.execute(delete(User).where(User.id == owner_id))


@pytest.fixture
def pg_engine() -> Iterator[Engine]:
    """Ouvrir le moteur avec le secret du rôle applicatif monté dans le conteneur.

    Le schéma doit déjà avoir été créé par le service migrations. Utiliser le rôle
    API dans les parcours démontre qu'ils fonctionnent sans les droits DDL ni le
    mot de passe administrateur. Le pool est libéré à la fin du scénario.
    """
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    try:
        yield engine
    finally:
        engine.dispose()


def test_concurrent_session_activity_keeps_the_latest_instant(
    pg_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deux lectures du même cookie peuvent confirmer leur activité dans l'ordre inverse."""
    label = uuid4().hex
    email = f"session-activity-{label}@example.com"
    settings = Settings(_env_file=None)
    mailbox = Mailbox()
    app = create_app(settings, pg_engine, mailbox)
    ready, resume = Event(), Event()

    def pause_first_update(
        _connection: Connection, _cursor: object, statement: str, *_args: object
    ) -> None:
        """Suspendre la requête ancienne après sa lecture, avant l'écriture SQL."""
        if not ready.is_set() and statement.startswith("UPDATE auth_sessions SET last_seen_at"):
            ready.set()
            assert resume.wait(timeout=10)

    headers = {"Origin": settings.public_web_url}
    with (
        TestClient(app, client=(f"{label}-a", 50000), headers=headers) as first,
        TestClient(app, client=(f"{label}-b", 50001), headers=headers) as second,
    ):
        try:
            register_verified(first, mailbox, email)
            initial = login(first, email)
            assert initial.status_code == 200
            absolute = datetime.fromisoformat(initial.json()["expires_at"])
            cookie = first.cookies[settings.auth_cookie_name]
            # Les deux clients représentent deux requêtes issues de la même session.
            second.cookies.set(settings.auth_cookie_name, cookie)
            earlier = now_utc() + timedelta(minutes=1)
            latest = earlier + timedelta(minutes=5)
            instants = iter((earlier, latest))
            monkeypatch.setattr(dependencies, "now_utc", lambda: next(instants))

            event.listen(pg_engine, "before_cursor_execute", pause_first_update)
            try:
                with ThreadPoolExecutor(max_workers=1) as workers:
                    delayed = workers.submit(first.get, "/auth/me")
                    try:
                        assert ready.wait(timeout=10)
                        newer = second.get("/auth/me")
                    finally:
                        resume.set()
                    older = delayed.result(timeout=15)
            finally:
                event.remove(pg_engine, "before_cursor_execute", pause_first_update)

            idle = timedelta(seconds=settings.auth_idle_seconds)
            deadline = min(latest + idle, absolute)
            for response in (newer, older):
                assert response.status_code == 200
                assert datetime.fromisoformat(response.json()["idle_expires_at"]) == deadline
                assert datetime.fromisoformat(response.json()["expires_at"]) == absolute
            with Session(pg_engine) as database:
                stored = database.scalar(
                    select(AuthSession).where(AuthSession.token_hash == token_digest(cookie))
                )
                assert stored is not None and stored.last_seen_at == latest
                assert stored.expires_at == absolute

            # L'ancienne échéance est dépassée. L'activité récente maintient encore l'accès.
            probe = earlier + idle + timedelta(seconds=1)
            monkeypatch.setattr(dependencies, "now_utc", lambda: probe)
            assert first.get("/auth/me").status_code == 200
        finally:
            with Session(pg_engine) as database, database.begin():
                database.execute(delete(User).where(User.email == email))


@pytest.mark.parametrize("changed", ["password", "email", "inactive"])
def test_login_rechecks_credentials_after_concurrent_account_changes(
    pg_engine: Engine, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    """Une preuve vérifiée avant une modification de compte ne crée jamais un accès ancien."""
    label = uuid4().hex
    email = f"login-proof-{label}@example.com"
    new_email = f"login-new-{label}@example.com"
    replacement = hash_password(OTHER_PASSWORD)
    settings = Settings(_env_file=None)
    application = create_app(settings, pg_engine, Mailbox())
    now = now_utc()
    user_id = uuid4()
    with Session(pg_engine) as database:
        database.add(
            User(
                id=user_id,
                email=email,
                password_hash=hash_password(PASSWORD),
                is_active=True,
                email_verified_at=now,
                created_at=now,
            )
        )
        database.commit()
    verified, release = Event(), Event()

    def paused_verification(password: str, encoded: str) -> bool:
        """Laisser une transaction concurrente confirmer son changement après la comparaison."""
        valid = verify_password(password, encoded)
        verified.set()
        assert release.wait(timeout=15)
        return valid

    with TestClient(
        application, client=(label, 50000), headers={"Origin": settings.public_web_url}
    ) as client:
        headers = csrf_headers(client)
        try:
            monkeypatch.setattr(session_services, "verify_password", paused_verification)
            with ThreadPoolExecutor(max_workers=1) as workers:
                pending = workers.submit(
                    client.post,
                    "/auth/login",
                    json={"email": email, "password": PASSWORD},
                    headers=headers,
                )
                try:
                    assert verified.wait(timeout=10)
                    with Session(pg_engine) as database:
                        user = database.scalar(
                            select(User).where(User.id == user_id).with_for_update(nowait=True)
                        )
                        assert user is not None
                        if changed == "password":
                            user.password_hash = replacement
                        elif changed == "email":
                            user.email = new_email
                        else:
                            user.is_active = False
                        database.commit()
                finally:
                    release.set()
                result = pending.result(timeout=10)
            assert result.status_code == 401
            assert result.json()["error"]["code"] == "invalid_credentials"
            assert client.get("/auth/me").status_code == 401
        finally:
            with Session(pg_engine) as database:
                database.execute(delete(User).where(User.id == user_id))
                database.execute(
                    delete(AuthSession).where(
                        AuthSession.token_hash
                        == token_digest(client.cookies[settings.auth_cookie_name])
                    )
                )
                database.commit()


def test_real_database_flows_and_constraints(pg_engine: Engine) -> None:
    """Vérifier un parcours complet et les contraintes indépendamment de Pydantic.

    Les insertions directes en session SQL testent un email non normalisé, un doublon
    et un compte vérifié sans empreinte. Un rollback suit chaque violation pour poursuivre le
    parcours HTTP ; la suppression finale cible seulement l'email UUID de ce test.
    """
    label = uuid4().hex
    email = f"auth-{label}@example.com"
    mailbox = Mailbox()
    settings = Settings(_env_file=None)
    app = create_app(settings, pg_engine, mailbox)
    with TestClient(
        app, client=(label, 50000), headers={"Origin": settings.public_web_url}
    ) as client:
        try:
            register_verified(client, mailbox, email)
            assert login(client, email).status_code == 200
            assert client.get("/auth/me").json()["user"]["email"] == email
            with Session(pg_engine) as database:
                user = database.scalar(select(User).where(User.email == email))
                assert user is not None
                database.add(
                    User(
                        email=email.upper(),
                        password_hash="test",
                        created_at=now_utc(),
                        is_active=True,
                    )
                )
                with pytest.raises(IntegrityError):
                    database.commit()
                database.rollback()
                # La contrainte ajoutée pour le parcours différé interdit d'activer
                # un compte sans avoir défini son mot de passe dans la même transaction.
                user.password_hash = None
                with pytest.raises(IntegrityError):
                    database.commit()
                database.rollback()
                database.add(
                    User(email=email, password_hash="test", created_at=now_utc(), is_active=True)
                )
                with pytest.raises(IntegrityError):
                    database.commit()
                database.rollback()
            assert post(client, "/auth/logout", {}).status_code == 204
            assert client.get("/auth/me").status_code == 401
        finally:
            with Session(pg_engine) as database:
                database.execute(delete(User).where(User.email == email))
                database.commit()


def test_counter_is_atomic_across_workers(pg_engine: Engine) -> None:
    """Partager une fenêtre entre seize appels distribués sur huit threads.

    Tous utilisent la même clé et le même instant, avec un quota de cinq : compter
    exactement cinq succès vérifie l'incrément atomique entre connexions SQL.
    Le nettoyage vise l'empreinte de cette seule clé UUID, même si une assertion échoue.
    """
    label = uuid4().hex
    now = now_utc()
    try:
        with ThreadPoolExecutor(max_workers=8) as workers:
            results = list(
                workers.map(lambda _: rate_allowed(pg_engine, "race", label, 5, 60, now), range(16))
            )
        assert sum(results) == 5
    finally:
        with Session(pg_engine) as database:
            database.execute(
                delete(AuthRateLimit).where(AuthRateLimit.key == token_digest(f"race:{label}"))
            )
            database.commit()


def test_counter_progresses_with_all_business_connections_retained(pg_engine: Engine) -> None:
    """Un quota garde son commit autonome même si le pool métier PostgreSQL est plein."""
    settings = Settings(_env_file=None)
    business = create_engine(
        pg_engine.url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.1,
        connect_args=settings.database_connect_args,
    )
    counters = create_rate_limit_engine(settings, business)
    label = uuid4().hex
    try:
        with business.connect() as retained:
            retained.execute(text("SELECT 1"))
            assert rate_allowed(counters, "full-pool", label, 1, 60, now_utc())
            assert not rate_allowed(counters, "full-pool", label, 1, 60, now_utc())
            retained.rollback()
        with Session(pg_engine) as database:
            saved = database.get(AuthRateLimit, token_digest(f"full-pool:{label}"))
            assert saved is not None and saved.attempts == 2
    finally:
        counters.dispose()
        business.dispose()
        with Session(pg_engine) as database:
            database.execute(
                delete(AuthRateLimit).where(AuthRateLimit.key == token_digest(f"full-pool:{label}"))
            )
            database.commit()


def test_reset_link_is_consumed_once_under_concurrency(pg_engine: Engine) -> None:
    """Soumettre le même lien depuis deux navigateurs connectés et deux threads.

    Les clients ont des cookies et jetons CSRF distincts pour isoler la course sur
    la consommation du lien. Les résultats doivent être un succès et un refus ;
    les deux anciennes sessions doivent ensuite échouer sur /me. Le nettoyage
    supprime le compte UUID et les éventuels contextes anonymes propres aux clients.
    """
    label = uuid4().hex
    email = f"auth-race-{label}@example.com"
    mailbox = Mailbox()
    settings = Settings(_env_file=None)
    app = create_app(settings, pg_engine, mailbox)
    cookies: list[str] = []
    with (
        TestClient(
            app, client=(label, 50000), headers={"Origin": settings.public_web_url}
        ) as first,
        TestClient(
            app, client=(label, 50001), headers={"Origin": settings.public_web_url}
        ) as second,
    ):
        try:
            register_verified(first, mailbox, email)
            assert login(first, email).status_code == 200
            assert login(second, email).status_code == 200
            post(first, "/auth/password-reset/request", {"email": email})
            token = mailbox.token()
            for client in (first, second):
                csrf_headers(client)
            # Les deux POST passent par les vraies routes et connexions PostgreSQL.
            # Le résultat attendu ne dépend pas du navigateur qui gagne la course.
            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(
                    workers.map(
                        lambda client: (
                            post(
                                client,
                                "/auth/password-reset/confirm",
                                {"token": token, "password": OTHER_PASSWORD},
                            ).status_code
                        ),
                        (first, second),
                    )
                )
            assert sorted(results) == [200, 400]
            assert first.get("/auth/me").status_code == second.get("/auth/me").status_code == 401
        finally:
            cookies.extend(client.cookies[settings.auth_cookie_name] for client in (first, second))
            with Session(pg_engine) as database:
                database.execute(delete(User).where(User.email == email))
                database.execute(
                    delete(AuthSession).where(
                        AuthSession.token_hash.in_([token_digest(cookie) for cookie in cookies])
                    )
                )
                database.commit()


def test_email_proof_is_consumed_once_under_concurrency(pg_engine: Engine) -> None:
    """Soumettre la même première preuve depuis deux sessions du même compte.

    La première confirmation ne ferme aucune session, ce qui isole le refus
    d'usage répété du lien. Le second lien termine ensuite le changement depuis
    un navigateur et ferme l'autre. Le nettoyage cible seulement les deux
    adresses UUID créées, y compris si l'adresse a déjà été remplacée.
    """
    label = uuid4().hex
    old_email = f"email-race-{label}@example.com"
    new_email = f"email-new-{label}@example.com"
    mailbox = Mailbox()
    settings = Settings(_env_file=None)
    app = create_app(settings, pg_engine, mailbox)
    with (
        TestClient(
            app, client=(label, 50000), headers={"Origin": settings.public_web_url}
        ) as first,
        TestClient(
            app, client=(label, 50001), headers={"Origin": settings.public_web_url}
        ) as second,
    ):
        try:
            register_verified(first, mailbox, old_email)
            assert login(first, old_email).status_code == 200
            assert login(second, old_email).status_code == 200
            old_proof, new_proof = request_change(first, mailbox, new_email)
            calls = [(client, csrf_headers(client)) for client in (first, second)]
            start = Barrier(2)

            def confirm(call: tuple[TestClient, dict[str, str]]) -> int:
                """Démarrer les deux POST après préparation des cookies et en-têtes."""
                client, headers = call
                start.wait(timeout=10)
                return client.post(
                    "/auth/email-change/confirm", json={"token": old_proof}, headers=headers
                ).status_code

            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(confirm, calls))
            assert sorted(results) == [200, 400]
            for client in (first, second):
                assert client.get("/auth/me").json()["user"]["email"] == old_email
                pending = client.get("/auth/email-change").json()["pending"]
                assert pending["new_email"] == new_email
                assert pending["old_email_confirmed"] is True
                assert pending["new_email_confirmed"] is False
            result = post(first, "/auth/email-change/confirm", {"token": new_proof})
            assert result.status_code == 200 and result.json()["completed"] is True
            assert first.get("/auth/me").json()["user"]["email"] == new_email
            assert second.get("/auth/me").status_code == 401
        finally:
            with Session(pg_engine) as database:
                database.execute(delete(User).where(User.email.in_([old_email, new_email])))
                database.commit()


def test_email_collision_rolls_back_losing_account(
    pg_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forcer deux confirmations finales avant leur écriture de la même adresse.

    Les comptes et sessions sont distincts. La barrière intervient après les
    précontrôles d'adresse disponible, pour exercer réellement la contrainte
    unique PostgreSQL. Un seul commit réussit ; l'autre conserve sa première
    preuve, son adresse et sa session. Aucun accès d'un compte réel n'est utilisé.
    """
    label = uuid4().hex
    emails = [f"email-{index}-{label}@example.com" for index in range(2)]
    target = f"email-shared-{label}@example.com"
    mailbox = Mailbox()
    settings = Settings(_env_file=None)
    app = create_app(settings, pg_engine, mailbox)
    with (
        TestClient(
            app, client=(f"{label}-0", 50000), headers={"Origin": settings.public_web_url}
        ) as first,
        TestClient(
            app, client=(f"{label}-1", 50001), headers={"Origin": settings.public_web_url}
        ) as second,
    ):
        try:
            calls: list[tuple[TestClient, str, dict[str, str]]] = []
            for client, email in zip((first, second), emails, strict=True):
                register_verified(client, mailbox, email)
                assert login(client, email).status_code == 200
                old_proof, new_proof = request_change(client, mailbox, target)
                assert (
                    post(client, "/auth/email-change/confirm", {"token": old_proof}).status_code
                    == 200
                )
                calls.append((client, new_proof, csrf_headers(client)))
            prepared = Barrier(2)

            def coordinated_revocation(database: Session, user: User, now: datetime) -> None:
                """Laisser les deux routes atteindre l'autoflush avec la même adresse."""
                prepared.wait(timeout=10)
                revoke_account_access(database, user, now)

            monkeypatch.setattr(account_security, "revoke_account_access", coordinated_revocation)

            def confirm(call: tuple[TestClient, str, dict[str, str]]) -> int:
                """Conserver le cookie propre à chaque propriétaire dans son POST final."""
                client, proof, headers = call
                return client.post(
                    "/auth/email-change/confirm", json={"token": proof}, headers=headers
                ).status_code

            with ThreadPoolExecutor(max_workers=2) as workers:
                results = list(workers.map(confirm, calls))
            assert sorted(results) == [200, 409]
            for client, email, result in zip((first, second), emails, results, strict=True):
                assert client.get("/auth/me").json()["user"]["email"] == (
                    target if result == 200 else email
                )
                pending = client.get("/auth/email-change").json()["pending"]
                if result == 200:
                    assert pending is None
                else:
                    assert pending["old_email_confirmed"] is True
                    assert pending["new_email_confirmed"] is False
            with Session(pg_engine) as database:
                assert len(database.scalars(select(User).where(User.email == target)).all()) == 1
        finally:
            with Session(pg_engine) as database:
                database.execute(delete(User).where(User.email.in_([*emails, target])))
                database.commit()
