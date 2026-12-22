"""Vérifier les publications, les preuves et les refus de contournement par l'API réelle.

Le premier texte publié, les changements mineurs et les changements importants sont
exercés séparément. Les accords restent explicites et atomiques avec l'inscription ; un
brouillon ou une version ancienne ne doit pas valider le parcours courant.
"""

from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from crin_serein.auth.models import AccountToken, User
from crin_serein.auth.security import now_utc
from crin_serein.auth.services import issue_token
from crin_serein.core.config import Settings
from crin_serein.terms.models import TermsAcceptance
from scripts.bootstrap_admin import bootstrap_admin
from tests.auth_support import (
    PASSWORD,
    Mailbox,
    csrf_headers,
    login,
    post,
    register_verified,
)


@pytest.fixture
def terms_admin(auth_client: TestClient, database_engine: Engine, settings: Settings) -> TestClient:
    """Partir d'une base vide avec la même création administrative qu'en exploitation."""
    bootstrap_admin(database_engine, settings, "laura@example.com", PASSWORD)
    assert login(auth_client).status_code == 200
    return auth_client


def draft(client: TestClient, version: str = "1.0", important: bool = True) -> dict[str, Any]:
    """Préparer un texte fictif par le contrat administratif, sans le publier implicitement."""
    response = post(
        client,
        "/admin/terms",
        {
            "version": version,
            "content": f"Texte fictif des CGU {version}.\nUn second paragraphe.",
            "change_summary": f"Changements de la version {version}.",
            "requires_acceptance": important,
        },
    )
    assert response.status_code == 201, response.json()
    return response.json()  # type: ignore[no-any-return]


def publish(client: TestClient, document: dict[str, Any]) -> dict[str, Any]:
    """Publier explicitement la dernière révision effectivement relue."""
    response = post(
        client, f"/admin/terms/{document['id']}/publish", {"revision": document["revision"]}
    )
    assert response.status_code == 200, response.json()
    return response.json()  # type: ignore[no-any-return]


def accept(client: TestClient, document: dict[str, Any]) -> Any:
    """Soumettre une case cochée pour le texte affiché, comme l'écran du compte."""
    return post(
        client, "/auth/terms/accept", {"terms_version_id": document["id"], "accepted": True}
    )


def test_bootstrap_publication_and_published_immutability(terms_admin: TestClient) -> None:
    """Masquer les brouillons au public et forcer un premier accord même si la case est décochée."""
    assert terms_admin.get("/terms/current").json() is None
    created = draft(terms_admin, important=False)
    assert terms_admin.get("/auth/registration-status").json() == {"status": "terms_unavailable"}
    assert terms_admin.get(f"/terms/{created['id']}").status_code == 404
    saved = post(terms_admin, f"/admin/terms/{created['id']}/publish", {"revision": 999})
    assert saved.status_code == 409
    published = publish(terms_admin, created)
    assert terms_admin.get("/auth/registration-status").json() == {"status": "open"}
    assert published["requires_acceptance"] is True
    assert published["publication_number"] == 1
    assert terms_admin.get("/terms/current").json() == published
    assert terms_admin.get("/auth/me").json()["terms_acceptance_required"] is True
    assert terms_admin.get("/admin/terms").status_code == 200
    assert terms_admin.get("/admin/users").json()["error"]["code"] == "terms_acceptance_required"
    forbidden = terms_admin.put(
        f"/admin/terms/{created['id']}",
        json={
            "version": "1.0",
            "content": "Texte remplacé.",
            "change_summary": "Réécriture.",
            "requires_acceptance": True,
            "revision": published["revision"],
        },
        headers=csrf_headers(terms_admin),
    )
    assert forbidden.status_code == 409
    assert (
        terms_admin.delete(
            f"/admin/terms/{created['id']}", headers=csrf_headers(terms_admin)
        ).status_code
        == 405
    )
    assert terms_admin.get(f"/terms/{created['id']}").json()["content"] == created["content"]


def test_registration_requires_explicit_current_terms_and_is_atomic(
    terms_admin: TestClient,
    mailbox: Mailbox,
    database_engine: Engine,
) -> None:
    """Un accord absent ou un texte remplacé ne consomme ni lien ni mot de passe."""
    initial = publish(terms_admin, draft(terms_admin))
    assert post(terms_admin, "/auth/logout", {}).status_code == 204
    assert post(terms_admin, "/auth/register", {"email": "nouvelle@example.com"}).status_code == 202
    token = mailbox.token()
    payload = {"token": token, "password": PASSWORD}
    for agreement in (
        {},
        {"terms_version_id": initial["id"], "accepted": False},
        {"terms_version_id": initial["id"], "accepted": "true"},
        {"terms_version_id": initial["id"], "accepted": 1},
    ):
        refused = terms_admin.post(
            "/auth/email-verification/confirm",
            json={**payload, **agreement},
            headers=csrf_headers(terms_admin),
        )
        assert refused.status_code == 422
    with Session(database_engine) as database:
        user = database.scalar(select(User).where(User.email == "nouvelle@example.com"))
        assert user is not None and user.email_verified_at is None and user.password_hash is None
        assert (
            database.scalar(select(AccountToken.used_at).where(AccountToken.user_id == user.id))
            is None
        )
        assert database.scalar(select(func.count()).select_from(TermsAcceptance)) == 0
    assert login(terms_admin).status_code == 200
    newer = publish(terms_admin, draft(terms_admin, "2.0"))
    assert post(terms_admin, "/auth/logout", {}).status_code == 204
    changed = terms_admin.post(
        "/auth/email-verification/confirm",
        json={**payload, "terms_version_id": initial["id"], "accepted": True},
        headers=csrf_headers(terms_admin),
    )
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "terms_changed"
    success = terms_admin.post(
        "/auth/email-verification/confirm",
        json={**payload, "terms_version_id": newer["id"], "accepted": True},
        headers=csrf_headers(terms_admin),
    )
    assert success.status_code == 200
    assert login(terms_admin, "nouvelle@example.com").json()["terms_acceptance_required"] is False
    history = terms_admin.get("/auth/terms").json()["acceptances"]
    assert len(history) == 1 and history[0]["terms_version_id"] == newer["id"]
    assert history[0]["context"] == "registration"


def test_minor_major_and_minor_after_major_preserve_proofs(
    terms_admin: TestClient,
    database_engine: Engine,
) -> None:
    """Une correction ne dispense jamais d'une modification importante encore non acceptée."""
    first = publish(terms_admin, draft(terms_admin))
    assert accept(terms_admin, first).json()["terms_acceptance_required"] is False
    first_proof = terms_admin.get("/auth/terms").json()["acceptances"][0]
    minor = publish(terms_admin, draft(terms_admin, "1.1", False))
    assert terms_admin.get("/horses").status_code == 200
    assert terms_admin.get("/auth/me").json()["terms_acceptance_required"] is False
    assert terms_admin.get("/auth/terms").json()["acceptances"] == [first_proof]
    publish(terms_admin, draft(terms_admin, "2.0"))
    latest = publish(terms_admin, draft(terms_admin, "2.1", False))
    for path in ("/horses", "/care-types", "/care-events", "/care-reminders", "/admin/users"):
        refusal = terms_admin.get(path)
        assert refusal.status_code == 403
        assert refusal.json()["error"]["code"] == "terms_acceptance_required"
    assert accept(terms_admin, minor).status_code == 409
    assert terms_admin.get("/auth/me").status_code == 200
    assert terms_admin.get("/auth/email-change").status_code == 200
    assert terms_admin.get(f"/terms/{first['id']}").status_code == 200
    assert accept(terms_admin, latest).status_code == 200
    assert accept(terms_admin, latest).status_code == 200
    history = terms_admin.get("/auth/terms").json()["acceptances"]
    assert len(history) == 2 and history[1] == first_proof
    assert history[0]["context"] == "account"
    assert terms_admin.get("/horses").status_code == 200
    with Session(database_engine) as database:
        assert database.scalar(select(func.count()).select_from(TermsAcceptance)) == 2


def test_admin_permissions_csrf_duplicates_and_draft_conflicts(
    terms_admin: TestClient,
    mailbox: Mailbox,
) -> None:
    """Refuser les écritures forcées et les brouillons périmés sans écraser le texte récent."""
    created = draft(terms_admin)
    assert (
        post(
            terms_admin,
            "/admin/terms",
            {
                "version": "1.0",
                "content": "Autre.",
                "change_summary": "Autre.",
                "requires_acceptance": True,
            },
        ).status_code
        == 409
    )
    body = {
        key: created[key]
        for key in ("version", "content", "change_summary", "requires_acceptance", "revision")
    }
    body["content"] = "Texte mis à jour."
    assert terms_admin.put(f"/admin/terms/{created['id']}", json=body).status_code == 403
    saved = terms_admin.put(
        f"/admin/terms/{created['id']}", json=body, headers=csrf_headers(terms_admin)
    )
    assert saved.status_code == 200
    assert (
        terms_admin.put(
            f"/admin/terms/{created['id']}", json=body, headers=csrf_headers(terms_admin)
        ).status_code
        == 409
    )
    assert (
        post(
            terms_admin, f"/admin/terms/{created['id']}/publish", {"revision": created["revision"]}
        ).status_code
        == 409
    )
    published = publish(terms_admin, saved.json())
    assert terms_admin.get(f"/terms/{published['id']}").json()["content"] == "Texte mis à jour."
    assert post(terms_admin, "/auth/logout", {}).status_code == 204
    assert terms_admin.get("/admin/terms").status_code == 401
    register_verified(terms_admin, mailbox, "ordinaire@example.com")
    assert login(terms_admin, "ordinaire@example.com").status_code == 200
    assert terms_admin.get("/admin/terms").status_code == 403
    assert post(terms_admin, f"/admin/terms/{uuid4()}/publish", {"revision": 1}).status_code == 403
    history = terms_admin.get("/auth/terms").json()["acceptances"]
    assert len(history) == 1 and history[0]["context"] == "registration"


def test_no_published_terms_cannot_confirm_account(
    terms_admin: TestClient, mailbox: Mailbox, database_engine: Engine
) -> None:
    """Préserver les liens émis avant la mise à jour sans en délivrer de nouveaux."""
    draft(terms_admin)
    assert post(terms_admin, "/auth/logout", {}).status_code == 204
    # Une ancienne version autorisait l'inscription avant le premier texte.
    # Reconstituer uniquement cet état historique pour exercer la confirmation.
    with Session(database_engine) as database, database.begin():
        pending = User(email="attente@example.com", created_at=now_utc())
        database.add(pending)
        database.flush()
        token = issue_token(database, pending, "verify_email", 3600, now_utc())
    for path in ("/auth/register", "/auth/email-verification/request"):
        refused = post(terms_admin, path, {"email": "attente@example.com"})
        assert refused.status_code == 503
        assert refused.json()["error"]["code"] == "terms_unavailable"
    assert mailbox.messages == []
    response = terms_admin.post(
        "/auth/email-verification/confirm",
        json={
            "token": token,
            "password": PASSWORD,
            "terms_version_id": str(uuid4()),
            "accepted": True,
        },
        headers=csrf_headers(terms_admin),
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "terms_unavailable"
    with Session(database_engine) as database:
        assert database.scalars(select(AccountToken.used_at)).all() == [None]
