"""Vérifier les coordonnées privées, leurs preuves et la révocation des accès.

Ces scénarios utilisent les contrats HTTP et une boîte fictive. Ils vérifient
la réauthentification, les deux confirmations d'adresse, la propriété du lien,
la rotation des cookies et les refus sans mutation. Les courses entre connexions
PostgreSQL sont exercées séparément dans les tests du moteur réel.

L'avancement d'une seule preuve doit rester distinct du changement final de coordonnées.
Les lectures après refus vérifient aussi que l'ancienne adresse, le mot de passe et les
accès n'ont pas été modifiés partiellement.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from crin_serein.auth.models import EmailChangeRequest, User
from crin_serein.auth.security import now_utc, verify_password
from crin_serein.core.config import Settings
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


@pytest.mark.parametrize("remember", [False, True])
def test_password_change_rotates_only_current_browser_and_preserves_deadline(
    auth_client: TestClient,
    mailbox: Mailbox,
    settings: Settings,
    database_engine: Engine,
    remember: bool,
) -> None:
    """Conserver ce navigateur, fermer l'autre et invalider les anciennes demandes.

    L'UUID et l'échéance absolue sont inchangés. Le nouveau secret CSRF accompagne
    le nouveau cookie, et un lien de récupération ou d'email antérieur ne peut
    restaurer les accès après le changement réussi.
    """
    register_verified(auth_client, mailbox)
    before = login(auth_client, remember=remember)
    old_cookie = auth_client.cookies[settings.auth_cookie_name]
    with TestClient(
        create_app(settings, database_engine, mailbox), headers={"Origin": settings.public_web_url}
    ) as second:
        assert login(second).status_code == 200
        post(auth_client, "/auth/password-reset/request", {"email": "laura@example.com"})
        reset = mailbox.token()
        old_proof, _ = request_change(auth_client, mailbox)
        result = post(
            auth_client,
            "/auth/password/change",
            {"current_password": PASSWORD, "password": OTHER_PASSWORD},
        )
        assert result.status_code == 200
        assert result.json()["user"]["id"] == before.json()["user"]["id"]
        assert result.json()["expires_at"] == before.json()["expires_at"]
        assert result.json()["csrf_token"] != before.json()["csrf_token"]
        assert auth_client.cookies[settings.auth_cookie_name] != old_cookie
        assert ("Max-Age=" in result.headers["set-cookie"]) is remember
        assert auth_client.get("/auth/me").status_code == 200
        assert second.get("/auth/me").status_code == 401
        assert auth_client.get("/auth/email-change").json()["pending"] is None
        assert (
            post(auth_client, "/auth/email-change/confirm", {"token": old_proof}).status_code == 400
        )
        assert (
            post(
                auth_client, "/auth/password-reset/confirm", {"token": reset, "password": PASSWORD}
            ).status_code
            == 400
        )
        assert login(auth_client).status_code == 401
        assert (
            post(
                auth_client,
                "/auth/login",
                {"email": "laura@example.com", "password": OTHER_PASSWORD},
            ).status_code
            == 200
        )
        assert all(
            PASSWORD not in body and OTHER_PASSWORD not in body for _, _, body in mailbox.messages
        )


@pytest.mark.parametrize("path", ["/auth/password/change", "/auth/email-change/request"])
def test_private_changes_require_current_password_and_session(
    auth_client: TestClient, mailbox: Mailbox, database_engine: Engine, path: str
) -> None:
    """Un contexte anonyme puis une mauvaise réauthentification ne changent rien.

    Le compte reste connecté après le refus du mot de passe actuel. Aucun email
    de changement n'est envoyé et l'empreinte initiale est toujours utilisable.
    """
    payload = {
        "current_password": "secret-fictif-refuse-2026!",
        **(
            {"password": OTHER_PASSWORD}
            if path.endswith("change")
            else {"email": "nouvelle@example.com"}
        ),
    }
    assert post(auth_client, path, payload).status_code == 401
    register_verified(auth_client, mailbox)
    login(auth_client)
    mailbox.messages.clear()
    response = post(auth_client, path, payload)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "current_password_incorrect"
    assert "secret-fictif-refuse-2026!" not in response.text
    assert auth_client.get("/auth/me").status_code == 200
    assert not mailbox.messages
    with Session(database_engine) as database:
        user = database.scalar(select(User))
        assert user is not None and user.password_hash is not None
        assert verify_password(PASSWORD, user.password_hash)
        assert database.scalar(select(EmailChangeRequest)) is None


def test_private_mutations_reject_csrf_and_unchanged_values(
    auth_client: TestClient, mailbox: Mailbox
) -> None:
    """La session ne remplace pas CSRF, et un enregistrement identique est refusé."""
    register_verified(auth_client, mailbox)
    login(auth_client)
    headers = csrf_headers(auth_client)
    headers["X-CSRF-Token"] = "forged"
    assert (
        auth_client.post(
            "/auth/password/change",
            json={"current_password": PASSWORD, "password": OTHER_PASSWORD},
            headers=headers,
        ).status_code
        == 403
    )
    assert (
        post(
            auth_client,
            "/auth/password/change",
            {"current_password": PASSWORD, "password": PASSWORD},
        ).json()["error"]["code"]
        == "password_unchanged"
    )
    assert (
        post(
            auth_client,
            "/auth/email-change/request",
            {"email": "Laura@EXAMPLE.com", "current_password": PASSWORD},
        ).json()["error"]["code"]
        == "email_unchanged"
    )
    assert auth_client.get("/auth/me").json()["user"]["email"] == "laura@example.com"


@pytest.mark.parametrize("old_first", [True, False])
def test_email_changes_only_after_both_boxes_and_invalidates_old_access(
    auth_client: TestClient,
    mailbox: Mailbox,
    settings: Settings,
    database_engine: Engine,
    old_first: bool,
) -> None:
    """Confirmer dans chaque ordre et n'appliquer l'adresse qu'après les deux preuves.

    Le premier lien ne modifie ni l'adresse ni les sessions. Le second conserve
    l'UUID et ce navigateur, ferme l'autre et retire la récupération antérieure.
    L'ancienne adresse cesse ensuite de servir d'identifiant de connexion.
    """
    register_verified(auth_client, mailbox)
    before = login(auth_client)
    with TestClient(
        create_app(settings, database_engine, mailbox), headers={"Origin": settings.public_web_url}
    ) as second:
        login(second)
        post(auth_client, "/auth/password-reset/request", {"email": "laura@example.com"})
        reset = mailbox.token()
        old, new = request_change(auth_client, mailbox)
        first, last = (old, new) if old_first else (new, old)
        assert (
            auth_client.get("/auth/email-change/confirm", params={"token": first}).status_code
            == 405
        )
        initial = post(auth_client, "/auth/email-change/confirm", {"token": first})
        assert initial.status_code == 200 and initial.json()["completed"] is False
        assert initial.json()["session"] is None
        assert auth_client.get("/auth/me").json()["user"]["email"] == "laura@example.com"
        assert second.get("/auth/me").status_code == 200
        assert post(auth_client, "/auth/email-change/confirm", {"token": first}).status_code == 400
        result = post(auth_client, "/auth/email-change/confirm", {"token": last})
        assert result.status_code == 200 and result.json()["completed"] is True
        assert result.json()["pending"] is None
        assert result.json()["session"]["user"]["email"] == "nouvelle@example.com"
        assert result.json()["session"]["user"]["id"] == before.json()["user"]["id"]
        assert result.json()["session"]["expires_at"] == before.json()["expires_at"]
        assert second.get("/auth/me").status_code == 401
        assert post(auth_client, "/auth/email-change/confirm", {"token": last}).status_code == 400
        assert (
            post(
                auth_client,
                "/auth/password-reset/confirm",
                {"token": reset, "password": OTHER_PASSWORD},
            ).status_code
            == 400
        )
        assert login(auth_client).status_code == 401
        assert login(auth_client, "nouvelle@example.com").status_code == 200


def test_cancel_replace_expire_and_password_reset_invalidate_email_proofs(
    auth_client: TestClient, mailbox: Mailbox
) -> None:
    """Les preuves appartiennent à une demande encore valide et au mot de passe en service.

    Annulation, remplacement, expiration et récupération sont testés sans attendre
    réellement. Aucune de ces preuves anciennes ne doit modifier l'adresse actuelle.
    """
    register_verified(auth_client, mailbox)
    login(auth_client)
    old, _ = request_change(auth_client, mailbox)
    assert post(auth_client, "/auth/email-change/cancel", {}).status_code == 200
    assert post(auth_client, "/auth/email-change/confirm", {"token": old}).status_code == 400
    previous, _ = request_change(auth_client, mailbox)
    active, _ = request_change(auth_client, mailbox, "autre@example.com")
    assert post(auth_client, "/auth/email-change/confirm", {"token": previous}).status_code == 400
    with patch(
        "crin_serein.api.account_security.now_utc", return_value=now_utc() + timedelta(minutes=31)
    ):
        assert post(auth_client, "/auth/email-change/confirm", {"token": active}).status_code == 400
        assert auth_client.get("/auth/email-change").json()["pending"] is None
    post(auth_client, "/auth/password-reset/request", {"email": "laura@example.com"})
    reset = mailbox.token()
    assert (
        post(
            auth_client,
            "/auth/password-reset/confirm",
            {"token": reset, "password": OTHER_PASSWORD},
        ).status_code
        == 200
    )
    assert (
        post(
            auth_client, "/auth/login", {"email": "laura@example.com", "password": OTHER_PASSWORD}
        ).status_code
        == 200
    )
    assert post(auth_client, "/auth/email-change/confirm", {"token": active}).status_code == 400


def test_other_account_cannot_consume_proof_or_read_pending_request(
    auth_client: TestClient, mailbox: Mailbox, settings: Settings, database_engine: Engine
) -> None:
    """La possession d'un lien ne remplace pas l'identité du compte concerné."""
    register_verified(auth_client, mailbox)
    login(auth_client)
    old, _ = request_change(auth_client, mailbox)
    with TestClient(
        create_app(settings, database_engine, mailbox), headers={"Origin": settings.public_web_url}
    ) as other:
        register_verified(other, mailbox, "marie@example.com")
        login(other, "marie@example.com")
        assert other.get("/auth/email-change").json()["pending"] is None
        assert post(other, "/auth/email-change/confirm", {"token": old}).status_code == 400
        assert (
            auth_client.get("/auth/email-change").json()["pending"]["old_email_confirmed"] is False
        )


def test_existing_or_later_claimed_address_never_overwrites_another_account(
    auth_client: TestClient, mailbox: Mailbox, settings: Settings, database_engine: Engine
) -> None:
    """Conserver une réponse générique au départ et recontrôler l'unicité à la fin.

    Une adresse occupée ne reçoit pas de preuve. Une adresse devenue occupée entre
    la demande et ses deux confirmations refuse le commit, avec sessions inchangées.
    """
    register_verified(auth_client, mailbox)
    login(auth_client)
    with TestClient(
        create_app(settings, database_engine, mailbox), headers={"Origin": settings.public_web_url}
    ) as other:
        register_verified(other, mailbox, "prise@example.com")
        mailbox.messages.clear()
        used = post(
            auth_client,
            "/auth/email-change/request",
            {"email": "prise@example.com", "current_password": PASSWORD},
        )
        assert used.status_code == 202 and len(mailbox.messages) == 1
        assert mailbox.messages[0][0] == "laura@example.com"
        old, new = request_change(auth_client, mailbox, "future@example.com")
        assert used.json() == {
            "message": (
                "Si cette adresse peut recevoir ce message, un email vous sera envoyé. "
                "Consultez aussi les indésirables."
            )
        }
        register_verified(other, mailbox, "future@example.com")
        post(auth_client, "/auth/email-change/confirm", {"token": old})
        rejected = post(auth_client, "/auth/email-change/confirm", {"token": new})
        assert rejected.status_code == 409
        assert auth_client.get("/auth/me").json()["user"]["email"] == "laura@example.com"
        assert (
            auth_client.get("/auth/email-change").json()["pending"]["new_email_confirmed"] is False
        )


def test_reauthentication_limit_is_shared_between_browsers(
    auth_client: TestClient, mailbox: Mailbox, settings: Settings, database_engine: Engine
) -> None:
    """Changer d'IP ne renouvelle pas le quota du mot de passe actuel du compte."""
    register_verified(auth_client, mailbox)
    login(auth_client)
    for _ in range(10):
        assert (
            post(
                auth_client,
                "/auth/password/change",
                {"current_password": "incorrect", "password": OTHER_PASSWORD},
            ).status_code
            == 403
        )
    with TestClient(
        create_app(settings, database_engine, mailbox),
        client=("autre-ip", 50001),
        headers={"Origin": settings.public_web_url},
    ) as other:
        login(other)
        result = post(
            other,
            "/auth/password/change",
            {"current_password": PASSWORD, "password": OTHER_PASSWORD},
        )
        assert result.status_code == 429 and result.headers["retry-after"] == "900"
