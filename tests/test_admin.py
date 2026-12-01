"""Vérifier les rôles et l'accès administratif à travers les vraies sessions HTTP.

Les modifications directes de rôle simulent l'outil d'exploitation de confiance.
Elles interviennent après connexion pour prouver le contrôle des droits en base.

Les parcours distinguent une session toujours valide d'un droit admin retiré depuis sa
création. La recherche, le filtre et les totaux sont contrôlés ensemble pour empêcher
qu'une page administrative expose une sélection incohérente.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from scripts.set_user_role import set_user_role
from tests.auth_support import Mailbox, login, post, register_verified


@pytest.fixture
def admin_client(auth_client: TestClient, mailbox: Mailbox, database_engine: Engine) -> TestClient:
    """Promouvoir le compte fictif après sa connexion sans remplacer son cookie."""
    register_verified(auth_client, mailbox)
    assert login(auth_client).json()["user"]["role"] == "user"
    set_user_role(database_engine, "laura@example.com", "admin")
    return auth_client


def test_users_default_to_user_and_registration_cannot_choose_role(
    auth_client: TestClient, mailbox: Mailbox, database_engine: Engine
) -> None:
    """Refuser une élévation par inscription et conserver le défaut avant et après activation."""
    forged = post(auth_client, "/auth/register", {"email": "intrus@example.com", "role": "admin"})
    assert forged.status_code == 422
    with Session(database_engine) as database:
        assert database.scalar(select(func.count()).select_from(User)) == 0
    register_verified(auth_client, mailbox)
    assert login(auth_client).json()["user"]["role"] == "user"
    assert auth_client.get("/auth/me").json()["user"]["role"] == "user"
    with Session(database_engine) as database:
        user = database.scalar(select(User))
        assert user is not None and user.role == "user"


def test_admin_list_rejects_visitors_and_regular_users(
    auth_client: TestClient, mailbox: Mailbox
) -> None:
    """Protéger aussi l'URL directe et les réponses de refus contre le cache."""
    anonymous = auth_client.get("/admin/users")
    assert anonymous.status_code == 401
    assert anonymous.headers["Cache-Control"] == "no-store"
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    refused = auth_client.get("/admin/users")
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "admin_required"
    assert refused.headers["Cache-Control"] == "no-store"
    assert "items" not in refused.json()


def test_admin_sees_paginated_accounts_without_secrets(
    admin_client: TestClient, database_engine: Engine
) -> None:
    """Inclure les comptes désactivés et en attente avec ordre stable et champs explicites."""
    now = now_utc()
    ids = sorted([uuid4(), uuid4()])
    with Session(database_engine) as database:
        database.add_all(
            [
                User(
                    id=ids[0],
                    email="attente@example.com",
                    display_name=None,
                    created_at=now + timedelta(days=1),
                ),
                User(
                    id=ids[1],
                    email="desactive@example.com",
                    is_active=False,
                    created_at=now + timedelta(days=1),
                ),
            ]
        )
        database.commit()
    first = admin_client.get("/admin/users?limit=2&offset=0")
    assert first.status_code == 200
    assert first.headers["Cache-Control"] == "no-store"
    assert first.json()["total"] == 3
    assert first.json()["limit"] == 2 and first.json()["offset"] == 0
    items = first.json()["items"]
    assert [item["id"] for item in items] == [str(identifier) for identifier in ids]
    assert items[0]["email_verified_at"] is None
    assert items[0]["display_name"] is None
    assert items[1]["is_active"] is False
    assert set(items[0]) == {
        "id",
        "email",
        "display_name",
        "role",
        "is_active",
        "email_verified_at",
        "created_at",
        "deletion_requested_at",
        "deletion_scheduled_at",
        "deletion_reminder_sent_at",
    }
    second = admin_client.get("/admin/users?limit=2&offset=2").json()
    assert len(second["items"]) == 1 and second["items"][0]["role"] == "admin"
    assert admin_client.get("/admin/users?offset=50").json()["items"] == []
    assert admin_client.get("/auth/me").json()["user"]["role"] == "admin"


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "offset=-1", "offset=2147483648"])
def test_admin_pagination_is_bounded(admin_client: TestClient, query: str) -> None:
    """Refuser une page négative, trop grande ou une lecture non bornée."""
    response = admin_client.get(f"/admin/users?{query}")
    assert response.status_code == 422
    assert response.headers["Cache-Control"] == "no-store"


@pytest.fixture
def searchable_admin(admin_client: TestClient, database_engine: Engine) -> TestClient:
    """Ajouter des comptes aux pseudos, emails et rôles distincts, sans mot de passe réel."""
    now = now_utc()
    accounts = [
        ("sara.martin@example.net", "Sara Martin", "user"),
        ("sara.dupont@example.net", "Sara Dupont", "admin"),
        ("nom-absent@example.net", None, "user"),
        ("special@example.net", "Pseudo 100%_/", "user"),
    ]
    with Session(database_engine) as database:
        database.add_all(
            User(
                email=email,
                display_name=name,
                role=role,
                created_at=now + timedelta(seconds=index + 1),
            )
            for index, (email, name, role) in enumerate(accounts)
        )
        database.commit()
    return admin_client


@pytest.mark.parametrize(
    ("role", "query", "emails"),
    [
        ("admin", "sara", {"sara.dupont@example.net"}),
        ("user", "SARA", {"sara.martin@example.net"}),
        (None, "SARA.MARTIN@EXAMPLE.NET", {"sara.martin@example.net"}),
        (None, "  Dupont   SARA  ", {"sara.dupont@example.net"}),
        (None, "sara example.net", {"sara.martin@example.net", "sara.dupont@example.net"}),
        (None, "nom-absent", {"nom-absent@example.net"}),
        (None, "%_/", {"special@example.net"}),
        (None, "inconnu", set()),
        (None, "' OR '1'='1", set()),
    ],
)
def test_role_and_text_filters_are_combined(
    searchable_admin: TestClient, role: str | None, query: str, emails: set[str]
) -> None:
    """Chercher dans le pseudo ou l'email avec mots cumulés et caractères LIKE littéraux."""
    params = {"q": query}
    if role is not None:
        params["role"] = role
    response = searchable_admin.get("/admin/users", params=params)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["total"] == len(emails)
    assert {item["email"] for item in response.json()["items"]} == emails


def test_filtered_total_and_pagination_use_the_same_accounts(searchable_admin: TestClient) -> None:
    """Compter uniquement les résultats du filtre avant de sélectionner une page."""
    first = searchable_admin.get(
        "/admin/users", params={"role": "user", "limit": 1, "offset": 0}
    ).json()
    second = searchable_admin.get(
        "/admin/users", params={"role": "user", "limit": 1, "offset": 1}
    ).json()
    assert first["total"] == second["total"] == 3
    assert first["items"][0]["email"] == "special@example.net"
    assert second["items"][0]["email"] == "nom-absent@example.net"
    assert first["items"][0]["role"] == second["items"][0]["role"] == "user"
    assert searchable_admin.get("/admin/users", params={"q": "  "}).json()["total"] == 5


@pytest.mark.parametrize("params", [{"role": "owner"}, {"q": "x" * 201}, {"q": "\x00"}])
def test_invalid_admin_filters_are_rejected(
    admin_client: TestClient, params: dict[str, str]
) -> None:
    """Borner la recherche et refuser les rôles inconnus avant d'exécuter la liste."""
    response = admin_client.get("/admin/users", params=params)
    assert response.status_code == 422
    assert response.headers["Cache-Control"] == "no-store"


def test_demotion_takes_effect_without_logging_out(
    admin_client: TestClient, database_engine: Engine
) -> None:
    """Retirer l'accès au prochain appel tout en conservant une session utilisateur valide."""
    assert admin_client.get("/admin/users").status_code == 200
    set_user_role(database_engine, "laura@example.com", "user")
    assert admin_client.get("/admin/users").status_code == 403
    assert admin_client.get("/auth/me").json()["user"]["role"] == "user"


@pytest.mark.parametrize("field", ["is_active", "email_verified_at"])
def test_admin_still_requires_active_verified_account(
    admin_client: TestClient, database_engine: Engine, field: str
) -> None:
    """Ne pas transformer le rôle admin en exception aux règles des comptes privés."""
    with Session(database_engine) as database:
        user = database.scalar(select(User).where(User.email == "laura@example.com"))
        assert user is not None
        setattr(user, field, False if field == "is_active" else None)
        database.commit()
    assert admin_client.get("/admin/users").status_code == 401


def test_role_tool_targets_only_existing_normalized_email(
    admin_client: TestClient, database_engine: Engine
) -> None:
    """Normaliser l'adresse sans promouvoir les autres comptes ni créer une cible manquante."""
    with Session(database_engine) as database:
        database.add(User(email="autre@example.com", created_at=now_utc()))
        database.commit()
    set_user_role(database_engine, "LAURA@EXAMPLE.COM", "admin")
    with pytest.raises(ValueError, match="Aucun compte"):
        set_user_role(database_engine, "inconnu@example.com", "admin")
    with Session(database_engine) as database:
        assert database.scalar(select(User.role).where(User.email == "autre@example.com")) == "user"
        assert database.scalar(select(func.count()).select_from(User)) == 2


def test_database_rejects_unknown_role(database_engine: Engine) -> None:
    """Faire respecter le contrat même lors d'une écriture qui contourne l'API."""
    with Session(database_engine) as database:
        database.add(User(email="role@example.com", role="owner", created_at=now_utc()))
        with pytest.raises(IntegrityError):
            database.commit()
