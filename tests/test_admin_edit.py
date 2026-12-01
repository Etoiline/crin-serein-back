"""Exercer les écritures administratives, leurs droits et la fermeture des sessions.

Les comptes, mots de passe et emails sont fictifs. Les scénarios vérifient aussi
qu'une réactivation ne rétablit pas une ancienne session et qu'un admin reste accessible.

Les réponses HTTP sont rapprochées de l'état réellement persisté : un refus ne doit ni
changer le rôle ni rouvrir les accès. Le contrôle du dernier administrateur doit
s'appliquer également quand l'appelant modifie son propre compte.
"""

from typing import cast
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from crin_serein.auth.dependencies import CurrentUser, require_admin
from crin_serein.auth.models import AccountToken, AuthSession, EmailChangeRequest, User
from crin_serein.auth.security import now_utc
from crin_serein.core.config import Settings
from scripts.set_user_role import set_user_role
from tests.auth_support import Mailbox, csrf_headers, login, post, register_verified, request_change


@pytest.fixture
def editor(auth_client: TestClient, mailbox: Mailbox, database_engine: Engine) -> TestClient:
    """Ouvrir une session admin par les parcours habituels et l'outil de confiance."""
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200
    set_user_role(database_engine, "laura@example.com", "admin")
    return auth_client


@pytest.fixture
def target(editor: TestClient, database_engine: Engine) -> UUID:
    """Créer un second compte vérifié avec le même mot de passe exclusivement fictif."""
    with Session(database_engine) as database:
        admin = database.scalar(select(User).where(User.email == "laura@example.com"))
        assert admin is not None
        user = User(
            email="managed@example.com",
            display_name="Camille",
            password_hash=admin.password_hash,
            email_verified_at=now_utc(),
            created_at=now_utc(),
        )
        database.add(user)
        database.commit()
        return user.id


def test_admin_can_promote_demote_disable_and_enable(editor: TestClient, target: UUID) -> None:
    """Confirmer chaque écriture avec l'identité et les seules propriétés autorisées."""
    for role, active in (("admin", True), ("user", True), ("user", False), ("user", True)):
        response = editor.put(
            f"/admin/users/{target}",
            json={"role": role, "is_active": active},
            headers=csrf_headers(editor),
        )
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json()["id"] == str(target)
        assert response.json()["role"] == role and response.json()["is_active"] is active
        assert response.json()["email"] == "managed@example.com"
        assert response.json()["display_name"] == "Camille"
        assert "password_hash" not in response.json()


def test_deactivation_revokes_access_permanently_until_new_login(
    editor: TestClient, target: UUID, database_engine: Engine, mailbox: Mailbox, settings: Settings
) -> None:
    """Fermer sessions et preuves sans supprimer le compte ni réactiver ses vieux cookies."""
    with TestClient(editor.app, headers={"Origin": settings.public_web_url}) as other:
        assert login(other, "managed@example.com").status_code == 200
        assert other.get("/auth/me").status_code == 200
        request_change(other, mailbox)
        assert (
            post(
                other, "/auth/password-reset/request", {"email": "managed@example.com"}
            ).status_code
            == 202
        )
        cookie = other.cookies[settings.auth_cookie_name]
        assert (
            editor.put(
                f"/admin/users/{target}",
                json={"role": "user", "is_active": False},
                headers=csrf_headers(editor),
            ).status_code
            == 200
        )
        assert other.get("/auth/me").status_code == 401
        assert login(other, "managed@example.com").status_code == 401
        with Session(database_engine) as database:
            assert database.get(User, target) is not None
            assert all(
                item.revoked_at is not None
                for item in database.scalars(
                    select(AuthSession).where(AuthSession.user_id == target)
                )
            )
            assert all(
                item.used_at is not None
                for item in database.scalars(
                    select(AccountToken).where(AccountToken.user_id == target)
                )
            )
            assert all(
                item.cancelled_at is not None
                for item in database.scalars(
                    select(EmailChangeRequest).where(EmailChangeRequest.user_id == target)
                )
            )
        assert (
            editor.put(
                f"/admin/users/{target}",
                json={"role": "user", "is_active": True},
                headers=csrf_headers(editor),
            ).status_code
            == 200
        )
        other.cookies.clear()
        other.cookies.set(settings.auth_cookie_name, cookie)
        assert other.get("/auth/me").status_code == 401
        other.cookies.clear()
        assert login(other, "managed@example.com").status_code == 200


@pytest.mark.parametrize(
    "payload", [{"role": "user", "is_active": True}, {"role": "admin", "is_active": False}]
)
@pytest.mark.parametrize("other_admin", ["none", "inactive", "unverified"])
def test_last_accessible_admin_is_preserved(
    editor: TestClient,
    target: UUID,
    database_engine: Engine,
    payload: dict[str, object],
    other_admin: str,
) -> None:
    """Ne pas compter un administrateur désactivé ou non vérifié comme solution de secours."""
    with Session(database_engine) as database:
        other = database.get(User, target)
        assert other is not None
        if other_admin != "none":
            other.role = "admin"
            other.is_active = other_admin != "inactive"
            if other_admin == "unverified":
                other.email_verified_at = None
        database.commit()
    own_id = editor.get("/auth/me").json()["user"]["id"]
    response = editor.put(f"/admin/users/{own_id}", json=payload, headers=csrf_headers(editor))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "last_admin_required"
    assert editor.get("/auth/me").json()["user"]["role"] == "admin"


@pytest.mark.parametrize("active", [True, False])
def test_admin_can_modify_self_when_another_admin_exists(
    editor: TestClient, target: UUID, database_engine: Engine, active: bool
) -> None:
    """Autoriser une modification de soi et appliquer immédiatement les nouveaux droits."""
    set_user_role(database_engine, "managed@example.com", "admin")
    own_id = editor.get("/auth/me").json()["user"]["id"]
    response = editor.put(
        f"/admin/users/{own_id}",
        json={"role": "user", "is_active": active},
        headers=csrf_headers(editor),
    )
    assert response.status_code == 200
    assert editor.get("/admin/users").status_code == (403 if active else 401)


def test_mutations_require_admin_and_csrf(
    editor: TestClient, target: UUID, settings: Settings
) -> None:
    """Refuser visiteur, compte ordinaire, origine étrangère et jeton manquant."""
    path = f"/admin/users/{target}"
    payload = {"role": "admin", "is_active": True}
    assert editor.put(path, json=payload).status_code == 403
    assert (
        editor.put(
            path, json=payload, headers={**csrf_headers(editor), "Origin": "https://intrus.example"}
        ).status_code
        == 403
    )
    with TestClient(editor.app, headers={"Origin": settings.public_web_url}) as other:
        assert other.put(path, json=payload, headers=csrf_headers(other)).status_code == 401
        assert login(other, "managed@example.com").status_code == 200
        assert other.put(path, json=payload, headers=csrf_headers(other)).status_code == 403


@pytest.mark.parametrize(
    "payload",
    [
        {"role": "owner", "is_active": True},
        {"role": "admin", "is_active": "true"},
        {"role": "user", "is_active": 1},
        {"role": "user"},
        {"is_active": True},
        {"role": "user", "is_active": True, "email": "intrus@example.com"},
    ],
)
def test_admin_edit_contract_is_strict(
    editor: TestClient, target: UUID, payload: dict[str, object]
) -> None:
    """Refuser les valeurs ambiguës, champs manquants et modifications hors périmètre."""
    response = editor.put(f"/admin/users/{target}", json=payload, headers=csrf_headers(editor))
    assert response.status_code == 422


def test_missing_target_returns_404(editor: TestClient) -> None:
    """Ne pas créer de compte lorsque la cible de l'édition n'existe plus."""
    response = editor.put(
        f"/admin/users/{uuid4()}",
        json={"role": "user", "is_active": True},
        headers=csrf_headers(editor),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "user_not_found"


def test_admin_role_is_rechecked_after_http_dependency(
    editor: TestClient, target: UUID, database_engine: Engine
) -> None:
    """Simuler une rétrogradation après la garde et refuser l'ancienne identité ORM."""

    def outdated_admin(user: CurrentUser) -> User:
        """Retirer le rôle avant que le service puisse prendre ses verrous."""
        set_user_role(database_engine, "laura@example.com", "user")
        return user

    app = cast(FastAPI, editor.app)
    app.dependency_overrides[require_admin] = outdated_admin
    try:
        response = editor.put(
            f"/admin/users/{target}",
            json={"role": "admin", "is_active": True},
            headers=csrf_headers(editor),
        )
        assert response.status_code == 403
        with Session(database_engine) as database:
            assert database.scalar(select(User.role).where(User.id == target)) == "user"
    finally:
        app.dependency_overrides.clear()
