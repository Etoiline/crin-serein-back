"""Tester l'installation sans créer de compte dans la base de travail.

Les scénarios utilisent des moteurs éphémères. Les secrets, générés pour ce
processus, ne doivent apparaître ni dans les arguments ni dans les messages
du terminal. Les tests de CGU poursuivent le parcours jusqu'à la publication.
"""

import os
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from getpass import GetPassWarning
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, delete, select
from sqlalchemy.orm import Session

from crin_serein.auth.models import AccountToken, AuthSession, User
from crin_serein.auth.security import hash_password, now_utc, verify_password
from crin_serein.core.config import Settings
from crin_serein.db.base import Base
from crin_serein.db.session import create_database_engine
from crin_serein.demo.models import DemoState
from crin_serein.terms.models import TermsAcceptance, TermsVersion
from scripts import bootstrap_admin
from tests.auth_support import OTHER_PASSWORD, PASSWORD, Mailbox, login, post

ADDRESS = "responsable@example.org"


def test_interactive_installation_without_terms_or_smtp(
    settings: Settings,
    database_engine: Engine,
    client: TestClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Un opérateur peut ouvrir l'administration sur une base neuve sans SMTP ni CGU."""
    with (
        patch.object(sys, "argv", ["bootstrap_admin"]),
        patch.object(bootstrap_admin, "Settings", return_value=settings),
        patch.object(bootstrap_admin, "create_database_engine", return_value=database_engine),
        # La commande ferme normalement son moteur. Conserver la base SQLite
        # en mémoire pour que le navigateur relise la transaction confirmée.
        patch.object(database_engine, "dispose"),
        patch("builtins.input", side_effect=[ADDRESS.upper(), "OUI"]),
        patch.object(bootstrap_admin, "getpass", side_effect=[PASSWORD, PASSWORD]),
    ):
        bootstrap_admin.main()
    report = capsys.readouterr()
    assert PASSWORD not in report.out + report.err
    assert ADDRESS not in (report.out + report.err).lower()
    with Session(database_engine) as database:
        admin = database.scalars(select(User)).one()
        assert admin.email == ADDRESS and admin.role == "admin"
        assert admin.is_active and admin.email_verified_at is not None
        assert admin.password_hash and verify_password(PASSWORD, admin.password_hash)
        for model in (TermsVersion, TermsAcceptance, AuthSession, AccountToken):
            assert database.scalar(select(model)) is None
    client.headers["origin"] = settings.public_web_url
    assert login(client, ADDRESS).status_code == 200
    assert client.get("/admin/terms").status_code == 200
    assert client.get("/terms/current").json() is None


def test_setup_does_not_echo_unexpected_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    """Un secret fourni par erreur ne doit pas être recopié dans le diagnostic."""
    with (
        patch.object(sys, "argv", ["bootstrap_admin", "--password", PASSWORD]),
        patch.object(bootstrap_admin, "Settings") as configure,
        pytest.raises(SystemExit) as failure,
    ):
        bootstrap_admin.main()
    assert failure.value.code == 2
    configure.assert_not_called()
    report = capsys.readouterr()
    assert PASSWORD not in report.out + report.err


@pytest.mark.parametrize("reason", ["cancel", "different", "visible"])
def test_interrupted_setup_keeps_credentials_private(
    reason: str, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    """Annulation, confirmation différente ou écho possible arrêtent la commande avant SQL."""

    def read_password(prompt: str) -> str:
        if reason == "visible":
            warnings.warn("Saisie visible", GetPassWarning, stacklevel=2)
        return OTHER_PASSWORD if "Confirmez" in prompt else PASSWORD

    with (
        patch.object(sys, "argv", ["bootstrap_admin"]),
        patch.object(bootstrap_admin, "Settings", return_value=settings),
        patch.object(bootstrap_admin, "create_database_engine") as connect,
        patch("builtins.input", side_effect=[ADDRESS, "NON" if reason == "cancel" else "OUI"]),
        patch.object(bootstrap_admin, "getpass", side_effect=read_password),
        pytest.raises(SystemExit) as failure,
    ):
        bootstrap_admin.main()
    assert failure.value.code == 2
    connect.assert_not_called()
    report = capsys.readouterr()
    assert all(
        value not in report.out + report.err for value in (ADDRESS, PASSWORD, OTHER_PASSWORD)
    )


def test_setup_never_upgrades_a_pending_account(
    database_engine: Engine, settings: Settings
) -> None:
    """Une demande héritée reste en attente, même avec une casse différente."""
    with Session(database_engine) as database, database.begin():
        database.add(User(email=ADDRESS, created_at=now_utc()))
    with pytest.raises(ValueError, match="déjà utilisée"):
        bootstrap_admin.bootstrap_admin(database_engine, settings, ADDRESS.upper(), PASSWORD)
    bootstrap_admin.bootstrap_admin(database_engine, settings, "autre@example.org", PASSWORD)
    with pytest.raises(ValueError, match="existe déjà"):
        bootstrap_admin.bootstrap_admin(database_engine, settings, "tiers@example.org", PASSWORD)
    with Session(database_engine) as database:
        pending = database.scalars(select(User).where(User.email == ADDRESS)).one()
        assert pending.role == "user" and pending.email_verified_at is None
        assert pending.password_hash is None
        assert len(database.scalars(select(User)).all()) == 2


def test_setup_rejects_an_existing_verified_user(
    database_engine: Engine, settings: Settings
) -> None:
    """Une base déjà utilisée relève de la procédure d'attribution explicite d'un rôle."""
    now = now_utc()
    with Session(database_engine) as database, database.begin():
        database.add(
            User(
                email="existant@example.org",
                password_hash=hash_password(PASSWORD),
                email_verified_at=now,
                created_at=now,
            )
        )
    with pytest.raises(ValueError, match="existe déjà"):
        bootstrap_admin.bootstrap_admin(database_engine, settings, ADDRESS, PASSWORD)


def test_setup_rejects_weak_credentials_and_demo_databases(
    database_engine: Engine, settings: Settings
) -> None:
    """Refuser aussi une ancienne base de démonstration dont le mode a été désactivé."""
    for password in ("court", PASSWORD + ADDRESS):
        with pytest.raises(ValueError):
            bootstrap_admin.bootstrap_admin(database_engine, settings, ADDRESS, password)
    demo = settings.model_copy(update={"demo_mode": True})
    with pytest.raises(ValueError, match="démonstration"):
        bootstrap_admin.bootstrap_admin(database_engine, demo, ADDRESS, PASSWORD)
    with Session(database_engine) as database, database.begin():
        database.add(DemoState(id=1, reset_at=now_utc()))
    with pytest.raises(ValueError, match="démonstration"):
        bootstrap_admin.bootstrap_admin(database_engine, settings, ADDRESS, PASSWORD)
    with Session(database_engine) as database:
        assert database.scalar(select(User)) is None


def check_concurrent_setup(engine: Engine, settings: Settings) -> None:
    """Deux connexions distinctes ne peuvent pas créer deux premiers administrateurs."""
    addresses = [f"installation-{uuid4().hex}@example.org" for _ in range(2)]
    # Chaque commande réelle a son propre processus Argon2. Ici, isoler la
    # concurrence SQL du plafond de hachages commun aux deux threads de test.
    ready = Barrier(2)
    encoded = hash_password(PASSWORD)

    def attempt(address: str) -> bool:
        ready.wait(timeout=10)
        try:
            bootstrap_admin.bootstrap_admin(engine, settings, address, PASSWORD)
        except ValueError as error:
            assert "existe déjà" in str(error)
            return False
        return True

    try:
        with (
            patch.object(bootstrap_admin, "hash_password", return_value=encoded),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            assert sorted(pool.map(attempt, addresses)) == [False, True]
        with Session(engine) as database:
            created = database.scalars(select(User).where(User.email.in_(addresses))).one()
            assert created.role == "admin"
    finally:
        # Le scénario PostgreSQL retire uniquement le compte fictif de cette course.
        with Session(engine) as database, database.begin():
            database.execute(delete(User).where(User.email.in_(addresses)))


def test_concurrent_first_admin_commands(tmp_path: Path, settings: Settings) -> None:
    """Exercer deux connexions SQLite sur un fichier temporaire partagé."""
    engine = create_engine(f"sqlite+pysqlite:///{(tmp_path / 'setup.sqlite').as_posix()}")
    try:
        Base.metadata.create_all(engine)
        check_concurrent_setup(engine, settings)
    finally:
        engine.dispose()


@pytest.mark.postgres
@pytest.mark.skipif(
    os.environ.get("CRIN_CI_FIRST_ADMIN") != "1",
    reason="Réserver la création du premier administrateur à la base jetable de verify_ci.py",
)
def test_concurrent_first_admin_commands_postgres() -> None:
    """Vérifier le verrou PostgreSQL après les migrations avec le seul rôle applicatif."""
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    try:
        check_concurrent_setup(engine, settings)
    finally:
        engine.dispose()


def test_closed_registration_creates_no_account_or_message(
    auth_client: TestClient, database_engine: Engine, mailbox: Mailbox
) -> None:
    """Une lecture publique ou un ancien onglet ne peut pas amorcer un compte privilégié."""
    status = auth_client.get("/auth/registration-status")
    assert status.json() == {"status": "terms_unavailable"}
    assert status.headers["cache-control"] == "no-store"
    assert "set-cookie" not in status.headers
    for path in ("/auth/register", "/auth/email-verification/request"):
        response = post(auth_client, path, {"email": ADDRESS})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "terms_unavailable"
    assert not mailbox.messages
    with Session(database_engine) as database:
        assert database.scalar(select(User)) is None
        assert database.scalar(select(AccountToken)) is None
