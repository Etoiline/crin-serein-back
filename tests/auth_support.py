"""Fournir les utilitaires des tests HTTP et PostgreSQL d'authentification.

Les aides suivent les mêmes échanges que le navigateur : préparation CSRF,
soumission JSON, confirmation puis connexion. Elles ne contournent pas les routes
pour fabriquer un compte vérifié. Mailbox remplace le transport email en mémoire,
sans connexion réseau et sans journaliser les liens personnels des scénarios.

Les comptes de test suivent ainsi les mêmes préconditions que les utilisateurs :
possession de l'adresse, accord requis et cookies de session. Les helpers évitent de
masquer une régression de route derrière une création directe des objets en base.
"""

import re
import secrets
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy.orm import Session

from crin_serein.auth.email_templates import EmailContent, render_email
from crin_serein.auth.security import now_utc
from crin_serein.terms.models import TermsRegistry, TermsVersion

# Générer les mots de passe des comptes fictifs une fois par processus de test.
# Les scénarios partagent ces valeurs pour comparer l'ancien et le nouveau secret,
# sans conserver de mot de passe réutilisable dans les sources versionnées.
PASSWORD = secrets.token_urlsafe(24)
OTHER_PASSWORD = secrets.token_urlsafe(24)


class Mailbox:
    """Capturer les triplets destinataire, sujet et corps dans une instance de test.

    Le protocole EmailSender accepte cet objet par sa méthode send. Une nouvelle
    instance isole chaque scénario et permet de vérifier les envois ou leur absence.
    """

    def __init__(self) -> None:
        """Créer une boîte vide, sans état partagé entre scénarios."""
        self.messages: list[tuple[str, str, str]] = []

    def send(self, recipient: str, content: EmailContent) -> None:
        """Capturer la version texte du contenu commun, sans fournisseur ni sortie.

        Le triplet existant conserve les assertions de liens et de confidentialité.
        Le transport SMTP assemble séparément le HTML et le logo : ses tests lisent
        la structure MIME réellement transmise plutôt que cette boîte fictive.
        """
        self.messages.append((recipient, content.subject, render_email(content).text))

    def token(self) -> str:
        """Extraire le secret du dernier message contenant un lien au format attendu.

        L'assertion échoue si le parcours n'a pas émis de lien correct. Le test
        conserve la valeur pour un POST explicite, comme le formulaire React.
        """
        match = re.search(r"#token=([A-Za-z0-9_-]{43})", self.messages[-1][2])
        assert match is not None
        return match.group(1)


def csrf_headers(client: TestClient) -> dict[str, str]:
    """Préparer le cookie courant et l'en-tête CSRF depuis le contrat public.

    TestClient conserve automatiquement Set-Cookie. L'origine autorisée appartient
    aux en-têtes du client construit par la fixture, afin que chaque écriture
    traverse réellement les contrôles CSRF de l'application.
    """
    response = client.get("/auth/csrf")
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def delete_revision(client: TestClient, path: str, revision: str) -> Response:
    """Confirmer sans corps, avec la révision que l'écran avait réellement affichée.

    Seul le jeton CSRF est récupéré au dernier moment. Relire la ressource ici
    effacerait la différence entre un ancien écran et une nouvelle confirmation.
    """
    return client.delete(
        path,
        headers={
            **csrf_headers(client),
            "Content-Type": "application/json",
            "X-Revision": revision,
        },
    )


def assert_protected_delete(
    client: TestClient, path: str, stale_revision: str, conflict_code: str
) -> None:
    """Vérifier les trois refus avant que le scénario ne relise les données conservées."""
    headers = {**csrf_headers(client), "Content-Type": "application/json"}
    for extra in ({}, {"X-Revision": "uuid-incorrect"}):
        invalid = client.delete(path, headers={**headers, **extra})
        assert invalid.status_code == 422
        assert invalid.json()["error"]["fields"] == ["revision"]
        assert "uuid-incorrect" not in invalid.text

    refused = delete_revision(client, path, stale_revision)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == conflict_code


def post(client: TestClient, path: str, payload: dict[str, Any]) -> Any:
    """Envoyer un POST JSON avec un jeton relu après une éventuelle rotation de session.

    Les tests visant une protection refusée appellent directement client.post
    lorsqu'ils doivent volontairement supprimer ou falsifier cet échange.
    """
    # Les anciens scénarios de compte représentent désormais une case CGU cochée.
    # Les tests d'absence/refus utilisent client.post pour ne pas ajouter cet accord.
    if path == "/auth/email-verification/confirm" and "terms_version_id" not in payload:
        current = client.get("/terms/current").json()
        assert current is not None, "Publier les CGU avant la demande de lien du scénario."
        payload = {**payload, "terms_version_id": current["id"], "accepted": True}
    return client.post(path, json=payload, headers=csrf_headers(client))


def ensure_test_terms(client: TestClient) -> None:
    """Préparer une publication fictive avant les scénarios d'inscription ouverte.

    Seuls les scénarios qui ont besoin d'un texte l'installent. Le client HTTP
    brut et la demande de lien laissent donc une base neuve réellement vide.
    """
    response = client.get("/terms/current")
    assert response.status_code == 200
    current = response.json()
    if current is None:
        assert isinstance(client.app, FastAPI)
        now = now_utc()
        with Session(client.app.state.database_engine) as database:
            registry = database.get(TermsRegistry, 1)
            if registry is None:
                registry = TermsRegistry(id=1, publication_count=0)
                database.add(registry)
            registry.publication_count += 1
            database.add(
                TermsVersion(
                    version="tests-1.0",
                    content="CGU fictives réservées aux tests.",
                    change_summary="Première version fictive.",
                    requires_acceptance=True,
                    created_at=now,
                    updated_at=now,
                    published_at=now,
                    publication_number=registry.publication_count,
                )
            )
            database.commit()


def register_verified(
    client: TestClient, mailbox: Mailbox, email: str = "laura@example.com"
) -> None:
    """Inscrire puis confirmer un compte fictif par les seuls contrats HTTP publics.

    Le secret vient de la boîte injectée et sa confirmation choisit le mot de passe
    final. Cette aide n'ouvre pas de session authentifiée : login reste une étape
    distincte, conformément au parcours utilisé par l'application.
    """
    ensure_test_terms(client)
    assert (
        post(
            client,
            "/auth/register",
            {"email": email, "display_name": "Laura"},
        ).status_code
        == 202
    )
    assert (
        post(
            client,
            "/auth/email-verification/confirm",
            {"token": mailbox.token(), "password": PASSWORD},
        ).status_code
        == 200
    )


def login(client: TestClient, email: str = "laura@example.com", remember: bool = False) -> Any:
    """Tenter une connexion avec la valeur initiale et le mode de durée demandé.

    La réponse est retournée sans imposer un succès : les scénarios vérifient
    aussi le refus de cette ancienne valeur après une récupération.
    """
    return post(
        client, "/auth/login", {"email": email, "password": PASSWORD, "remember_me": remember}
    )


def request_change(
    client: TestClient, mailbox: Mailbox, email: str = "nouvelle@example.com"
) -> tuple[str, str]:
    """Demander deux preuves et lire les derniers liens des boîtes fictives.

    Aucune valeur n'est imprimée. Les deux liens sont indépendants et destinés
    respectivement à l'ancienne adresse et à la nouvelle adresse demandée.
    Cette aide reste commune aux scénarios rapides et aux courses PostgreSQL.
    """
    assert (
        post(
            client, "/auth/email-change/request", {"email": email, "current_password": PASSWORD}
        ).status_code
        == 202
    )
    tokens = []
    for _, _, body in mailbox.messages[-2:]:
        match = re.search(r"#token=([A-Za-z0-9_-]{43})", body)
        assert match is not None
        tokens.append(match.group(1))
    assert tokens[0] != tokens[1]
    return tokens[0], tokens[1]
