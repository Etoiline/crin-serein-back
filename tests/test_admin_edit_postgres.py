"""Exercer les écritures administratives concurrentes sur PostgreSQL réel.

Chaque scénario crée deux comptes UUID et retire seulement ces comptes. Les
administrateurs déjà présents sont conservés et pris en compte dans l'invariant.

Les barrières rapprochent les décisions concurrentes au lieu de compter sur un délai
aléatoire. Le résultat attendu porte sur l'invariant global : les deux opérations ne
peuvent pas supprimer ensemble le dernier accès administratif utilisable.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from crin_serein.auth.dependencies import CurrentUser, require_admin
from crin_serein.auth.models import User
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.main import create_app
from scripts.set_user_role import set_user_role
from tests.auth_support import Mailbox, csrf_headers, login, register_verified

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1",
        reason="Lancer database-tests pour PostgreSQL",
    ),
]


@pytest.mark.parametrize("scope", ["self", "cross"])
@pytest.mark.parametrize("operation", ["role", "active"])
def test_concurrent_admin_changes_preserve_an_accessible_admin(scope: str, operation: str) -> None:
    """Revalider les acteurs et garder un admin malgré deux gardes HTTP déjà franchies."""
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    label = uuid4().hex
    emails = [f"admin-edit-{index}-{label}@example.com" for index in range(2)]
    mailbox = Mailbox()
    app = create_app(settings, engine, mailbox)
    gate = Barrier(2)

    def synchronized_admin(user: CurrentUser) -> User:
        """Faire passer les deux contrôles initiaux avant de laisser commencer les écritures."""
        admin = require_admin(user)
        gate.wait(timeout=15)
        return admin

    try:
        with Session(engine) as database:
            baseline = (
                database.scalar(
                    select(func.count())
                    .select_from(User)
                    .where(
                        User.role == "admin",
                        User.is_active.is_(True),
                        User.email_verified_at.is_not(None),
                    )
                )
                or 0
            )
        with (
            TestClient(
                app, client=(label + "a", 50000), headers={"Origin": settings.public_web_url}
            ) as first,
            TestClient(
                app, client=(label + "b", 50001), headers={"Origin": settings.public_web_url}
            ) as second,
        ):
            try:
                clients = [first, second]
                ids = []
                headers = []
                for client, email in zip(clients, emails, strict=True):
                    register_verified(client, mailbox, email)
                    assert login(client, email).status_code == 200
                    set_user_role(engine, email, "admin")
                    ids.append(client.get("/auth/me").json()["user"]["id"])
                    headers.append(csrf_headers(client))
                app.dependency_overrides[require_admin] = synchronized_admin

                def change(index: int) -> int:
                    """Modifier soi-même ou l'autre administrateur avec sa propre session."""
                    target_id = ids[index if scope == "self" else 1 - index]
                    return (
                        clients[index]
                        .put(
                            f"/admin/users/{target_id}",
                            json={
                                "role": "user" if operation == "role" else "admin",
                                "is_active": operation != "active",
                            },
                            headers=headers[index],
                        )
                        .status_code
                    )

                with ThreadPoolExecutor(max_workers=2) as workers:
                    statuses = sorted(workers.map(change, range(2)))
                if scope == "cross":
                    # Le second acteur perd son rôle ou sa session avant d'obtenir le verrou.
                    assert statuses == ([200, 403] if operation == "role" else [200, 401])
                elif baseline == 0:
                    assert statuses == [200, 409]
                else:
                    # Sur une base locale déjà administrée, les deux changements sont licites.
                    assert statuses == [200, 200]
                with Session(engine) as database:
                    accessible = (
                        database.scalar(
                            select(func.count())
                            .select_from(User)
                            .where(
                                User.role == "admin",
                                User.is_active.is_(True),
                                User.email_verified_at.is_not(None),
                            )
                        )
                        or 0
                    )
                    assert accessible >= max(1, baseline)
            finally:
                app.dependency_overrides.clear()
                with Session(engine) as database:
                    database.execute(delete(User).where(User.email.in_(emails)))
                    database.commit()
    finally:
        engine.dispose()
