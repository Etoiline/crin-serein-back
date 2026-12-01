"""Vérifier les rôles sur le vrai schéma Alembic avec le compte SQL de l'API.

Une transaction annulée conserve les données de travail pendant le contrôle du
schéma. Le parcours HTTP retire uniquement ses comptes fictifs identifiés par UUID.

Les contraintes du rôle et les droits du compte SQL sont contrôlés sur le schéma
réellement migré. Le nettoyage ciblé et les transactions annulées évitent d'utiliser une
purge globale comme méthode de préparation des scénarios.
"""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.main import create_app
from scripts.set_user_role import set_user_role
from tests.auth_support import Mailbox, login, register_verified

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        os.environ.get("POSTGRES_SECURITY_TESTS") != "1",
        reason="Lancer database-tests pour PostgreSQL",
    ),
]


def test_migrated_roles_default_and_constraints() -> None:
    """Exercer le défaut SQL, les deux rôles permis et les refus de NULL ou rôle inconnu."""
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                user_id = uuid4()
                inserted_role = connection.execute(
                    text(
                        "INSERT INTO users (id, email, is_active, created_at) "
                        "VALUES (:id, :email, true, :created_at) RETURNING role"
                    ),
                    {
                        "id": user_id,
                        "email": f"roles-{user_id}@example.com",
                        "created_at": now_utc(),
                    },
                ).scalar_one()
                assert inserted_role == "user"
                for role in ("admin", "user"):
                    assert (
                        connection.execute(
                            text("UPDATE users SET role = :role WHERE id = :id RETURNING role"),
                            {"role": role, "id": user_id},
                        ).scalar_one()
                        == role
                    )
                for invalid in ("owner", None):
                    with pytest.raises(IntegrityError), connection.begin_nested():
                        connection.execute(
                            text("UPDATE users SET role = :role WHERE id = :id"),
                            {"role": invalid, "id": user_id},
                        )
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_admin_filters_and_filtered_total_on_postgres() -> None:
    """Vérifier les filtres combinés, la casse Unicode et la pagination sur le vrai SQL."""
    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    label = uuid4().hex
    emails = [f"admin-search-{index}-{label}@example.com" for index in range(3)]
    mailbox = Mailbox()
    try:
        with TestClient(
            create_app(settings, engine, mailbox),
            client=(label, 50000),
            headers={"Origin": settings.public_web_url},
        ) as client:
            try:
                register_verified(client, mailbox, emails[0])
                assert login(client, emails[0]).status_code == 200
                set_user_role(engine, emails[0], "admin")
                with Session(engine) as database:
                    database.add_all(
                        User(email=email, display_name="Élodie", created_at=now_utc())
                        for email in emails[1:]
                    )
                    database.commit()
                params: dict[str, str | int] = {"q": f"ÉLODIE {label}", "role": "user", "limit": 1}
                first = client.get("/admin/users", params=params)
                assert first.status_code == 200
                assert first.json()["total"] == 2
                assert len(first.json()["items"]) == 1
                second = client.get("/admin/users", params={**params, "offset": 1})
                assert second.status_code == 200
                assert second.json()["total"] == 2
                assert first.json()["items"][0]["id"] != second.json()["items"][0]["id"]
                assert (
                    client.get(
                        "/admin/users", params={"q": f"ÉLODIE {label}", "role": "admin"}
                    ).json()["total"]
                    == 0
                )
            finally:
                with Session(engine) as database:
                    database.execute(delete(User).where(User.email.in_(emails)))
                    database.commit()
    finally:
        engine.dispose()
