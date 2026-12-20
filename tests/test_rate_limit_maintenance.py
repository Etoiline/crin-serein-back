"""Vérifier le coût des quotas et le cycle de vie des purges techniques.

Les horloges fixes démontrent les bornes des fenêtres ; les événements imposent les
courses sans attente arbitraire. SQLite vérifie les transactions et contrats locaux,
les verrous SKIP LOCKED sont exercés séparément sur PostgreSQL.
"""

import asyncio
import logging
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Connection, Engine, create_engine, event, select, update
from sqlalchemy.engine import ExecutionContext
from sqlalchemy.orm import Session

from crin_serein import main
from crin_serein.auth import maintenance
from crin_serein.auth.models import AuthRateLimit
from crin_serein.auth.security import as_utc, now_utc, token_digest
from crin_serein.auth.services import rate_allowed
from crin_serein.core.config import Settings
from crin_serein.db.base import Base
from tests.auth_support import Mailbox


def test_quota_only_upserts_and_resets_its_own_expired_window(database_engine: Engine) -> None:
    """Compter aussi les refus sans DELETE, avec remise à un à l'échéance exacte."""
    now = now_utc()
    key = token_digest("login:one")
    with Session(database_engine) as database:
        database.add(AuthRateLimit(key="unrelated", attempts=9, expires_at=now))
        database.commit()
    operations: list[str] = []

    def observe(
        connection: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        """Ne garder que le verbe SQL, sans valeur d'IP ni d'email."""
        operations.append(statement.split(None, 1)[0].upper())

    event.listen(database_engine, "before_cursor_execute", observe)
    try:
        assert rate_allowed(database_engine, "login", "one", 1, 60, now)
        assert not rate_allowed(database_engine, "login", "one", 1, 60, now + timedelta(seconds=1))
        assert not rate_allowed(database_engine, "login", "one", 1, 60, now + timedelta(seconds=59))
        assert rate_allowed(database_engine, "login", "one", 1, 60, now + timedelta(seconds=60))
    finally:
        event.remove(database_engine, "before_cursor_execute", observe)
    assert operations == ["INSERT"] * 4
    with Session(database_engine) as database:
        current = database.get(AuthRateLimit, key)
        assert current is not None
        assert current.attempts == 1
        assert as_utc(current.expires_at) == now + timedelta(seconds=120)
        # Le compteur étranger attend la maintenance, indépendamment des tentatives.
        assert database.get(AuthRateLimit, "unrelated") is not None


def test_cleanup_removes_one_bounded_batch_and_preserves_live_windows(
    database_engine: Engine,
) -> None:
    """Un retard exige plusieurs passages ; la borne exacte est déjà expirée."""
    now = now_utc()
    with Session(database_engine) as database:
        database.add_all(
            [
                AuthRateLimit(key="oldest", attempts=2, expires_at=now - timedelta(seconds=2)),
                AuthRateLimit(key="older", attempts=3, expires_at=now - timedelta(seconds=1)),
                AuthRateLimit(key="boundary", attempts=4, expires_at=now),
                AuthRateLimit(key="live", attempts=5, expires_at=now + timedelta(seconds=1)),
            ]
        )
        database.commit()

    assert maintenance.purge_expired_rate_limits(database_engine, 2, now) == 2
    with Session(database_engine) as database:
        assert set(database.scalars(select(AuthRateLimit.key))) == {"boundary", "live"}
    assert maintenance.purge_expired_rate_limits(database_engine, 2, now) == 1
    assert maintenance.purge_expired_rate_limits(database_engine, 2, now) == 0
    with Session(database_engine) as database:
        current = database.get(AuthRateLimit, "live")
        assert current is not None
        assert current.attempts == 5
        assert as_utc(current.expires_at) == now + timedelta(seconds=1)


def test_cleanup_preserves_a_counter_refreshed_after_selection(tmp_path: Path) -> None:
    """Une deuxième connexion renouvelle la fenêtre juste avant la suppression."""
    now = now_utc()
    engine = create_engine(f"sqlite+pysqlite:///{(tmp_path / 'cleanup.sqlite').as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as database:
        database.add(AuthRateLimit(key="refreshed", attempts=9, expires_at=now))
        database.commit()
    refreshed = False

    def renew(
        connection: Connection,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        """Imposer le renouvellement après la lecture des clés, sans minuterie."""
        nonlocal refreshed
        if not refreshed and statement.lstrip().upper().startswith("DELETE"):
            refreshed = True
            with engine.begin() as writer:
                writer.execute(
                    update(AuthRateLimit)
                    .where(AuthRateLimit.key == "refreshed")
                    .values(attempts=1, expires_at=now + timedelta(seconds=60))
                )

    event.listen(engine, "before_cursor_execute", renew)
    try:
        assert maintenance.purge_expired_rate_limits(engine, 1, now) == 0
        assert refreshed
        with Session(engine) as database:
            current = database.get(AuthRateLimit, "refreshed")
            assert current is not None
            assert current.attempts == 1
            assert as_utc(current.expires_at) == now + timedelta(seconds=60)
    finally:
        event.remove(engine, "before_cursor_execute", renew)
        engine.dispose()


@pytest.mark.parametrize("batch_size", [0, -1])
def test_cleanup_rejects_an_unbounded_batch(database_engine: Engine, batch_size: int) -> None:
    """Une limite négative ne doit jamais devenir une sélection SQL sans borne."""
    with pytest.raises(ValueError):
        maintenance.purge_expired_rate_limits(database_engine, batch_size)


@pytest.mark.parametrize("auth_cleanup", [False, True])
def test_cleanup_retries_after_failure_and_stops_without_waiting(
    database_engine: Engine,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
    auth_cleanup: bool,
) -> None:
    """Une panne est retentée après l'intervalle, sans secret SQL dans le journal."""
    sweep_name = "purge_authentication_records" if auth_cleanup else "purge_expired_rate_limits"
    worker = maintenance.auth_cleanup_loop if auth_cleanup else maintenance.rate_limit_cleanup_loop
    batch_size = (
        settings.auth_cleanup_batch_size if auth_cleanup else settings.rate_limit_cleanup_batch_size
    )
    interval = (
        settings.auth_cleanup_interval_seconds
        if auth_cleanup
        else settings.rate_limit_cleanup_interval_seconds
    )

    async def exercise() -> None:
        """Déclencher le prochain intervalle virtuellement, puis arrêter le worker."""
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        intervals: list[int] = []
        wait_for = asyncio.wait_for

        def sweep(engine: Engine, batch_size: int) -> int:
            """Échouer une fois ; le second passage termine le scénario."""
            if not intervals:
                raise RuntimeError("paramètre SQL confidentiel")
            loop.call_soon_threadsafe(stopped.set)
            return 0

        async def next_interval(event_wait: Any, *, timeout: int) -> None:
            """Simuler l'échéance sans attendre une minute ni laisser de coroutine ouverte."""
            intervals.append(timeout)
            if len(intervals) == 1:
                event_wait.close()
                raise TimeoutError
            await wait_for(event_wait, timeout=2)

        with (
            patch.object(maintenance, sweep_name, side_effect=sweep) as purge,
            patch.object(asyncio, "wait_for", side_effect=next_interval),
        ):
            await worker(database_engine, settings, stopped)
            assert purge.call_count == 2
            purge.assert_called_with(database_engine, batch_size)
        assert intervals == [interval] * 2

    with caplog.at_level(logging.ERROR, logger=maintenance.__name__):
        asyncio.run(exercise())
    assert "reprise au prochain passage" in caplog.text
    assert "confidentiel" not in caplog.text


@pytest.mark.parametrize("demo_mode", [False, True])
@pytest.mark.parametrize(
    ("setting_name", "worker_name"),
    [
        ("rate_limit_cleanup_enabled", "rate_limit_cleanup_loop"),
        ("auth_cleanup_enabled", "auth_cleanup_loop"),
    ],
)
def test_lifespan_runs_cleanup_without_email_or_account_jobs(
    database_engine: Engine,
    settings: Settings,
    demo_mode: bool,
    setting_name: str,
    worker_name: str,
) -> None:
    """Le transport injecté et la démo n'empêchent ni le démarrage ni l'arrêt de la purge."""
    configuration = Settings(
        _env_file=None,
        **{
            **settings.model_dump(),
            "demo_mode": demo_mode,
            "account_jobs_enabled": False,
            "email_mode": "disabled",
            setting_name: True,
        },
    )
    started = Event()
    lifecycle: list[str] = []

    async def cleanup(engine: Engine, settings: Settings, stopped: asyncio.Event) -> None:
        """Attendre le vrai signal du lifespan, sans toucher à la connexion SQLite partagée."""
        assert engine is database_engine
        assert settings is configuration
        lifecycle.append("started")
        started.set()
        await stopped.wait()
        lifecycle.append("stopped")

    with (
        patch.object(main, worker_name, side_effect=cleanup),
        # La restauration du carnet fictif est couverte par test_demo ; ce test
        # observe uniquement l'indépendance des tâches et leur ordre d'arrêt.
        patch.object(main, "seed_demo"),
        patch.object(database_engine, "dispose", side_effect=lambda: lifecycle.append("disposed")),
    ):
        with TestClient(main.create_app(configuration, database_engine, Mailbox())):
            assert started.wait(timeout=5)
            assert lifecycle == ["started"]
        assert lifecycle == ["started", "stopped", "disposed"]


@pytest.mark.parametrize("worker_name", ["rate_limit_cleanup_loop", "auth_cleanup_loop"])
def test_lifespan_can_disable_cleanup(
    database_engine: Engine, settings: Settings, worker_name: str
) -> None:
    """La fixture isole les tests HTTP ; un ordonnanceur externe peut aussi prendre le relais."""
    with patch.object(main, worker_name) as cleanup:
        with TestClient(main.create_app(settings, database_engine, Mailbox())):
            cleanup.assert_not_called()
        cleanup.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rate_limit_cleanup_batch_size", 0),
        ("rate_limit_cleanup_batch_size", 10001),
        ("rate_limit_cleanup_interval_seconds", 0),
        ("rate_limit_cleanup_interval_seconds", 3601),
        ("auth_cleanup_batch_size", 0),
        ("auth_cleanup_batch_size", 10001),
        ("auth_cleanup_interval_seconds", 0),
        ("auth_cleanup_interval_seconds", 3601),
    ],
)
def test_cleanup_configuration_is_bounded(settings: Settings, field: str, value: int) -> None:
    """Refuser les réglages qui suppriment la pause ou permettent des lots excessifs."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{**settings.model_dump(), field: value})
