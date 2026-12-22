"""Exercer les contrats HTTP de l'authentification avec une base et des emails isolés.

Les tests traversent les vraies routes et dépendances : ils couvrent autant les
parcours réussis que les refus publics, le stockage des secrets, les cookies,
les quotas et la révocation. L'horloge est simulée pour l'expiration. SQLite suffit
à ces contrats ; les courses SQL sont vérifiées dans test_auth_postgres.py.

La réponse publique et l'état privé sont vérifiés conjointement, notamment après
expiration, quota ou preuve refusée. Cela protège les parcours où une erreur HTTP
correcte pourrait malgré tout laisser une session ou un lien utilisable en base.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from crin_serein.auth.models import AccountToken, AuthSession, User
from crin_serein.auth.security import now_utc, password_hasher, token_digest, verify_password
from crin_serein.core.config import Settings
from crin_serein.main import create_app
from tests.auth_support import (
    OTHER_PASSWORD,
    PASSWORD,
    Mailbox,
    csrf_headers,
    ensure_test_terms,
    login,
    post,
    register_verified,
)


def test_openapi_documents_real_error_envelope(client: TestClient) -> None:
    """Vérifier le contrat publié et l'absence de propriétés internes dans UserView.

    Le 422 est traité par le gestionnaire global, mais OpenAPI doit annoncer
    ErrorView comme le 401. Ce test protège les clients générés contre un schéma
    d'erreur ou de compte plus large que la réponse réellement autorisée.
    """
    schema = client.get("/openapi.json").json()
    for path, method, status in (("/auth/login", "post", "422"), ("/auth/me", "get", "401")):
        documented = schema["paths"][path][method]["responses"][status]
        assert documented["content"]["application/json"]["schema"]["$ref"].endswith("/ErrorView")
    user_fields = schema["components"]["schemas"]["UserView"]["properties"]
    assert "password_hash" not in user_fields and "is_active" not in user_fields
    registration = schema["components"]["schemas"]["RegisterInput"]
    assert set(registration["properties"]) == {"email", "display_name"}
    assert registration["required"] == ["email"]


def test_registration_confirmation_login_me_logout(
    auth_client: TestClient, mailbox: Mailbox, database_engine: Engine, settings: Settings
) -> None:
    """Suivre visiteur, inscription, confirmation, connexion, lecture et déconnexion.

    Les assertions relient les réponses au stockage : Argon2id pour le mot de
    passe, empreinte du cookie en base et secret de lien absent des empreintes.
    La rotation des deux secrets est observée au login. Réutiliser après logout
    une copie de l'ancien cookie doit échouer malgré sa présence dans le client.
    """
    assert auth_client.get("/auth/me").status_code == 401
    anonymous = csrf_headers(auth_client)
    old_cookie = auth_client.cookies[settings.auth_cookie_name]
    register_verified(auth_client, mailbox)
    result = login(auth_client)
    assert result.status_code == 200
    assert result.json()["user"]["email"] == "laura@example.com"
    assert result.json()["user"]["display_name"] == "Laura"
    assert "HttpOnly" in result.headers["set-cookie"]
    assert "SameSite=lax" in result.headers["set-cookie"]
    assert "Max-Age" not in result.headers["set-cookie"]
    assert old_cookie != auth_client.cookies[settings.auth_cookie_name]
    assert result.json()["csrf_token"] != anonymous["X-CSRF-Token"]
    cookie = auth_client.cookies[settings.auth_cookie_name]
    with Session(database_engine) as database:
        user = database.scalar(select(User))
        assert user is not None and user.password_hash is not None
        assert user.password_hash.startswith("$argon2id$")
        assert PASSWORD not in user.password_hash
        assert verify_password(PASSWORD, user.password_hash)
        stored = database.scalar(select(AuthSession).where(AuthSession.user_id == user.id))
        assert stored is not None and stored.token_hash == token_digest(cookie)
        token = database.scalar(select(AccountToken))
        assert token is not None and mailbox.token() != token.token_hash
    assert auth_client.get("/auth/me").status_code == 200
    assert post(auth_client, "/auth/logout", {}).status_code == 204
    assert auth_client.get("/auth/me").status_code == 401
    auth_client.cookies.set(settings.auth_cookie_name, cookie)
    assert auth_client.get("/auth/me").status_code == 401


def test_email_is_required_before_login_and_duplicate_never_overwrites(
    auth_client: TestClient, mailbox: Mailbox, database_engine: Engine
) -> None:
    """Inscrire sans secret, puis choisir le seul mot de passe depuis le lien email.

    La casse est normalisée et un doublon conserve le nom déjà enregistré. Aucun
    mot de passe ne permet la connexion avant confirmation, qui définit la valeur
    finale. Une nouvelle inscription après activation ne doit ni effacer cette
    empreinte ni remettre le compte en attente.
    """
    ensure_test_terms(auth_client)
    payload = {"email": "Laura@EXAMPLE.com", "display_name": "Laura"}
    first = post(auth_client, "/auth/register", payload)
    token = mailbox.token()
    with Session(database_engine) as database:
        pending = database.scalar(select(User))
        assert pending is not None and pending.password_hash is None
        assert pending.email_verified_at is None
    assert login(auth_client).json()["error"]["code"] == "invalid_credentials"
    duplicate = post(
        auth_client, "/auth/register", {"email": "laura@example.com", "display_name": "Autre nom"}
    )
    assert first.status_code == duplicate.status_code == 202
    assert first.json() == duplicate.json()
    assert (
        post(
            auth_client, "/auth/login", {"email": "laura@example.com", "password": OTHER_PASSWORD}
        ).status_code
        == 401
    )
    # La valeur choisie n'a pas besoin de correspondre à une première saisie :
    # il n'existe aucun mot de passe provisoire dans ce parcours.
    assert (
        post(
            auth_client,
            "/auth/email-verification/confirm",
            {"token": token, "password": OTHER_PASSWORD},
        ).status_code
        == 200
    )
    with Session(database_engine) as database:
        verified = database.scalar(select(User))
        assert verified is not None and verified.password_hash is not None
        encoded = verified.password_hash
    assert post(auth_client, "/auth/register", {"email": "laura@example.com"}).status_code == 202
    with Session(database_engine) as database:
        preserved = database.scalar(select(User))
        assert preserved is not None
        assert preserved.password_hash == encoded and preserved.email_verified_at is not None
        assert preserved.display_name == "Laura"
    assert login(auth_client).status_code == 401
    assert (
        post(
            auth_client, "/auth/login", {"email": "laura@example.com", "password": OTHER_PASSWORD}
        ).status_code
        == 200
    )


def test_registration_rejects_an_unused_password(
    auth_client: TestClient, mailbox: Mailbox, database_engine: Engine
) -> None:
    """Refuser un ancien formulaire qui transmet encore un secret au premier POST.

    Le contrat ne doit ni accepter silencieusement ni stocker une valeur inutilisée.
    Aucun compte ou email n'est créé, et le refus ne reproduit pas le secret envoyé.
    """
    response = post(
        auth_client, "/auth/register", {"email": "laura@example.com", "password": PASSWORD}
    )
    assert response.status_code == 422 and PASSWORD not in response.text
    assert not mailbox.messages
    with Session(database_engine) as database:
        assert database.scalar(select(User)) is None


def test_legacy_pending_password_cannot_be_used_before_verification(
    auth_client: TestClient, mailbox: Mailbox, database_engine: Engine
) -> None:
    """Préserver la compatibilité des anciens comptes en attente sans leur ouvrir l'accès.

    La migration conserve leurs empreintes historiques. Même une saisie qui correspond
    à cette ancienne empreinte doit échouer comme une adresse inconnue ; seul le lien
    permet de choisir le mot de passe final et de vérifier le compte.
    """
    ensure_test_terms(auth_client)
    assert post(auth_client, "/auth/register", {"email": "laura@example.com"}).status_code == 202
    token = mailbox.token()
    with Session(database_engine) as database:
        pending = database.scalar(select(User))
        assert pending is not None
        pending.password_hash = password_hasher.hash(PASSWORD)
        database.commit()
    assert login(auth_client).json()["error"]["code"] == "invalid_credentials"
    assert (
        post(
            auth_client,
            "/auth/email-verification/confirm",
            {"token": token, "password": OTHER_PASSWORD},
        ).status_code
        == 200
    )
    assert login(auth_client).status_code == 401
    assert (
        post(
            auth_client, "/auth/login", {"email": "laura@example.com", "password": OTHER_PASSWORD}
        ).status_code
        == 200
    )


def test_invalid_login_does_not_disclose_account(auth_client: TestClient, mailbox: Mailbox) -> None:
    """Comparer les réponses d'un compte connu et d'une adresse inexistante.

    Le même mauvais mot de passe doit produire un 401 et une enveloppe identique ;
    aucun message public ne permet de conclure que l'une des adresses est inscrite.
    """
    register_verified(auth_client, mailbox)
    known = post(
        auth_client, "/auth/login", {"email": "laura@example.com", "password": "incorrect"}
    )
    unknown = post(
        auth_client, "/auth/login", {"email": "absent@example.com", "password": "incorrect"}
    )
    assert known.status_code == unknown.status_code == 401
    assert known.json() == unknown.json()


def test_explicit_origin_list_excludes_preview(
    settings: Settings, database_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Une liste explicite limitée au développement reste prioritaire sur les valeurs locales."""
    # Reproduire une ancienne configuration transmise par Compose. Le navigateur
    # présente un jeton et un cookie valides. Seule l'origine doit être refusée.
    monkeypatch.setenv("ALLOWED_WEB_ORIGINS", '["http://127.0.0.1:5174"]')
    restricted = Settings(_env_file=None, **settings.model_dump(exclude={"allowed_web_origins"}))
    with TestClient(create_app(restricted, database_engine)) as client:
        headers = {**csrf_headers(client), "Origin": "http://127.0.0.1:4174"}
        response = client.post("/auth/logout", json={}, headers=headers)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "csrf_failed"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_preview_can_sign_in_and_out_with_csrf(
    auth_client: TestClient, mailbox: Mailbox, host: str
) -> None:
    """Exercer les écritures depuis le port du build avec la vraie garde CSRF."""
    auth_client.headers["Origin"] = f"http://{host}:4174"
    register_verified(auth_client, mailbox)
    assert login(auth_client).status_code == 200

    # Une origine reconnue ne dispense jamais du jeton de la session courante.
    # Le refus ne doit pas non plus déconnecter le propriétaire du cookie.
    refused = auth_client.post("/auth/logout", json={})
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "csrf_failed"
    assert auth_client.get("/auth/me").status_code == 200
    assert post(auth_client, "/auth/logout", {}).status_code == 204


@pytest.mark.parametrize(
    "problem", ["missing", "wrong", "origin", "subdomain", "port", "fetch-site", "long-token"]
)
def test_csrf_protects_public_login(auth_client: TestClient, problem: str) -> None:
    """Modifier un seul élément du contexte CSRF pour chaque cas de refus.

    Le cookie préparé reste présent, mais le jeton ou l'origine est absent, faux
    ou contradictoire. Sous-domaine ressemblant et Fetch Metadata sont testés
    séparément ; tous doivent conserver le refus public csrf_failed.
    """
    headers = csrf_headers(auth_client)
    if problem == "missing":
        headers = {}
    elif problem == "wrong":
        headers["X-CSRF-Token"] = "incorrect"
    elif problem == "origin":
        headers["Origin"] = "https://attacker.example.com"
    elif problem == "subdomain":
        headers["Origin"] = "http://evil.localhost:5174"
    elif problem == "port":
        # Le port voisin reste interdit même sur la boucle locale avec un
        # cookie et un jeton valides. Vite doit conserver son port strict.
        headers["Origin"] = "http://127.0.0.1:4175"
    elif problem == "fetch-site":
        headers["Sec-Fetch-Site"] = "cross-site"
    else:
        # Un en-tête très long ne peut servir de secret valide.
        headers["X-CSRF-Token"] = "x" * 500
    response = auth_client.post(
        "/auth/login", json={"email": "laura@example.com", "password": PASSWORD}, headers=headers
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_failed"


def test_csrf_rejects_form_and_token_from_another_browser(
    auth_client: TestClient, settings: Settings, database_engine: Engine, mailbox: Mailbox
) -> None:
    """Refuser une soumission HTML et un jeton récupéré dans un autre navigateur.

    La première requête conserve origine et cookie mais viole le contrat JSON.
    Le second client partage l'application et les données, avec son propre
    cookie : le jeton du premier contexte ne doit pas autoriser son écriture.
    """
    headers = csrf_headers(auth_client)
    response = auth_client.post("/auth/logout", data={"anything": "value"}, headers=headers)
    assert response.status_code == 415
    with TestClient(
        create_app(settings, database_engine, mailbox), headers={"Origin": settings.public_web_url}
    ) as other:
        csrf_headers(other)
        assert other.post("/auth/logout", json={}, headers=headers).status_code == 403


def test_password_reset_closes_every_session_and_link_is_single_use(
    auth_client: TestClient, mailbox: Mailbox, settings: Settings, database_engine: Engine
) -> None:
    """Récupérer un compte ayant deux sessions et plusieurs liens encore ouverts.

    La simple demande laisse fonctionner /me. Après confirmation, les deux cookies,
    l'ancien mot de passe, le lien utilisé et le lien précédent doivent être refusés.
    La notification ne contient aucun mot de passe, et seule la nouvelle valeur
    permet une connexion explicite.
    """
    register_verified(auth_client, mailbox)
    login(auth_client)
    with TestClient(
        create_app(settings, database_engine, mailbox), headers={"Origin": settings.public_web_url}
    ) as second:
        assert login(second).status_code == 200
        assert (
            post(
                auth_client, "/auth/password-reset/request", {"email": "laura@example.com"}
            ).status_code
            == 202
        )
        first_token = mailbox.token()
        post(auth_client, "/auth/password-reset/request", {"email": "laura@example.com"})
        token = mailbox.token()
        assert auth_client.get("/auth/me").status_code == 200
        result = post(
            auth_client,
            "/auth/password-reset/confirm",
            {"token": token, "password": OTHER_PASSWORD},
        )
        assert result.status_code == 200
        assert auth_client.get("/auth/me").status_code == second.get("/auth/me").status_code == 401
        assert "modifié" in mailbox.messages[-1][1]
        assert (
            PASSWORD not in mailbox.messages[-1][2]
            and OTHER_PASSWORD not in mailbox.messages[-1][2]
        )
        for old in (token, first_token):
            assert (
                post(
                    auth_client,
                    "/auth/password-reset/confirm",
                    {"token": old, "password": PASSWORD},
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


def test_email_requests_are_generic_and_rate_limited_silently_per_address(
    auth_client: TestClient, mailbox: Mailbox
) -> None:
    """Comparer les réponses génériques et observer la limite dans la boîte fictive.

    Des demandes connues et inconnues répondent pareil. Le quota par adresse
    limite les envois à trois sans modifier ce texte public ; un compte déjà
    vérifié ne reçoit pas de nouveau lien de vérification.
    """
    register_verified(auth_client, mailbox)
    mailbox.messages.clear()
    known = post(auth_client, "/auth/password-reset/request", {"email": "laura@example.com"})
    unknown = post(auth_client, "/auth/password-reset/request", {"email": "absent@example.com"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    for _ in range(3):
        assert (
            post(auth_client, "/auth/password-reset/request", {"email": "laura@example.com"}).json()
            == known.json()
        )
    assert len(mailbox.messages) == 3
    count = len(mailbox.messages)
    a = post(auth_client, "/auth/email-verification/request", {"email": "laura@example.com"})
    b = post(auth_client, "/auth/email-verification/request", {"email": "missing@example.com"})
    assert a.json() == b.json() and len(mailbox.messages) == count


def test_login_limits_are_independent_for_ip_and_email(auth_client: TestClient) -> None:
    """Atteindre d'abord le quota email, puis le quota IP avec d'autres adresses.

    Une tentative déjà refusée par email compte aussi dans le quota IP. Changer
    d'email ne doit pas contourner cette limite globale ; Retry-After annonce
    la fenêtre publique de quinze minutes.
    """
    for _ in range(10):
        assert (
            post(
                auth_client, "/auth/login", {"email": "absent@example.com", "password": "wrong"}
            ).status_code
            == 401
        )
    assert login(auth_client, "absent@example.com").status_code == 429
    for index in range(19):
        assert (
            post(
                auth_client,
                "/auth/login",
                {"email": f"other{index}@example.com", "password": "wrong"},
            ).status_code
            == 401
        )
    response = login(auth_client, "different@example.com")
    assert response.status_code == 429 and response.headers["retry-after"] == "900"


@pytest.mark.parametrize("remember", [False, True])
@pytest.mark.parametrize("kind", ["idle", "absolute"])
def test_session_expiration_is_enforced_by_server(
    auth_client: TestClient,
    mailbox: Mailbox,
    settings: Settings,
    remember: bool,
    kind: str,
    database_engine: Engine,
) -> None:
    """Tester les limites idle et absolute pour les deux modes de connexion.

    L'horloge est fixée à la création puis avancée à l'instant exact d'expiration.
    Pour le cas absolu, une activité récente est préparée en base afin de prouver
    qu'elle ne suffit pas à prolonger la borne totale. La présence du cookie
    persistant est observée séparément de ces contrôles serveur.
    """
    register_verified(auth_client, mailbox)
    base = now_utc()
    with patch("crin_serein.auth.session_services.now_utc", return_value=base):
        response = login(auth_client, remember=remember)
    assert response.status_code == 200
    if remember:
        assert "Max-Age=2592000" in response.headers["set-cookie"]
    seconds = (
        (settings.auth_remember_idle_seconds if remember else settings.auth_idle_seconds)
        if kind == "idle"
        else (
            settings.auth_remember_absolute_seconds if remember else settings.auth_absolute_seconds
        )
    )
    # Rendre l'inactivité encore valide isole le refus lié à la durée absolue.
    # Sans cette préparation, le test pourrait réussir pour la mauvaise raison.
    if kind == "absolute":
        with Session(database_engine) as database:
            current = database.scalar(select(AuthSession).where(AuthSession.user_id.is_not(None)))
            assert current is not None
            current.last_seen_at = base + timedelta(seconds=seconds - 1)
            database.commit()
    with patch(
        "crin_serein.auth.dependencies.now_utc", return_value=base + timedelta(seconds=seconds)
    ):
        assert auth_client.get("/auth/me").status_code == 401


def test_links_expire_have_separate_purposes_and_do_not_mutate_on_get(
    auth_client: TestClient, mailbox: Mailbox
) -> None:
    """Séparer ouverture GET, usage du lien, consommation unique et expiration.

    Un GET ou un POST au mauvais parcours ne consomme pas la confirmation valable.
    Son premier usage réussit, le second échoue. Un lien de récupération expiré
    est ensuite refusé sans remplacer le mot de passe déjà en service.
    """
    ensure_test_terms(auth_client)
    post(auth_client, "/auth/register", {"email": "laura@example.com"})
    token = mailbox.token()
    assert (
        auth_client.get("/auth/email-verification/confirm", params={"token": token}).status_code
        == 405
    )
    assert (
        post(
            auth_client, "/auth/password-reset/confirm", {"token": token, "password": PASSWORD}
        ).status_code
        == 400
    )
    assert (
        post(
            auth_client, "/auth/email-verification/confirm", {"token": token, "password": PASSWORD}
        ).status_code
        == 200
    )
    assert (
        post(
            auth_client, "/auth/email-verification/confirm", {"token": token, "password": PASSWORD}
        ).status_code
        == 400
    )
    post(auth_client, "/auth/password-reset/request", {"email": "laura@example.com"})
    reset = mailbox.token()
    with patch(
        "crin_serein.auth.recovery_services.now_utc", return_value=now_utc() + timedelta(minutes=31)
    ):
        assert (
            post(
                auth_client,
                "/auth/password-reset/confirm",
                {"token": reset, "password": OTHER_PASSWORD},
            ).status_code
            == 400
        )
    assert login(auth_client).status_code == 200


@pytest.mark.parametrize(
    "password", ["too-short", "passwordpassword", "laura@example.com", "a" * 129]
)
def test_password_policy_and_validation_never_echo_secrets(
    auth_client: TestClient, mailbox: Mailbox, password: str
) -> None:
    """Vérifier plusieurs refus de politique sans reproduire la saisie dans le 422.

    Trop court, courant, lié à l'email et trop long couvrent des chemins distincts.
    Le contrôle intervient à la confirmation, seule étape qui collecte ce secret.
    Tous retournent l'enveloppe publique et no-store sans la saisie ; une correction
    doit pouvoir réutiliser le même lien, y compris après un refus lié à l'email.
    """
    ensure_test_terms(auth_client)
    post(auth_client, "/auth/register", {"email": "laura@example.com"})
    token = mailbox.token()
    response = post(
        auth_client,
        "/auth/email-verification/confirm",
        {"token": token, "password": password},
    )
    assert response.status_code == 422
    assert password not in response.text
    assert response.json()["error"]["code"] in {"validation_error", "weak_password"}
    assert response.headers["cache-control"] == "no-store"
    assert (
        post(
            auth_client,
            "/auth/email-verification/confirm",
            {"token": token, "password": PASSWORD},
        ).status_code
        == 200
    )


def test_disabled_account_and_missing_transport_are_refused(
    auth_client: TestClient, mailbox: Mailbox, database_engine: Engine, settings: Settings
) -> None:
    """Contrôler l'état du compte à chaque accès puis refuser un transport absent.

    La désactivation est faite après connexion pour montrer qu'un cookie existant
    ne suffit plus à ouvrir /me. Une autre application sans boîte injectée doit
    ensuite refuser l'inscription nécessitant un email par un 503 public.
    """
    register_verified(auth_client, mailbox)
    login(auth_client)
    with Session(database_engine) as database:
        user = database.scalar(select(User))
        assert user is not None
        user.is_active = False
        database.commit()
    assert auth_client.get("/auth/me").status_code == 401
    assert login(auth_client).status_code == 401
    with TestClient(
        create_app(settings, database_engine), headers={"Origin": settings.public_web_url}
    ) as disabled:
        assert disabled.get("/auth/registration-status").json() == {"status": "email_unavailable"}
        response = post(disabled, "/auth/register", {"email": "new@example.com"})
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "email_unavailable"
