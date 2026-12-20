"""Fournir les contrôles d'identité, de CSRF, de rôle et de CGU aux routes.

Les alias typés indiquent les prérequis de chaque route. Les dépendances d'une
même requête partagent leur session SQLAlchemy.
"""

import secrets
from datetime import timedelta
from typing import Annotated, cast

from fastapi import Depends, Request
from sqlalchemy import case, select, update
from sqlalchemy.orm import Session

from crin_serein.auth.models import AuthSession, User
from crin_serein.auth.security import TOKEN_PATTERN, now_utc, token_digest
from crin_serein.auth.services import auth_error, find_session, is_session_valid
from crin_serein.core.config import Settings
from crin_serein.db.session import get_session

Database = Annotated[Session, Depends(get_session)]


def get_auth_settings(request: Request) -> Settings:
    """Lire la configuration injectée dans l'application qui traite la requête."""
    return cast(Settings, request.app.state.settings)


AuthSettings = Annotated[Settings, Depends(get_auth_settings)]


def require_csrf(request: Request, database: Database, settings: AuthSettings) -> AuthSession:
    """Valider l'origine, le JSON et le jeton CSRF de la session portée par le cookie.

    Un contexte anonyme protège aussi l'inscription et la connexion.
    Les routes privées vérifient séparément l'identité avec CurrentUser.
    """
    # Comparer l'origine entière distingue les sous-domaines et les ports.
    if (
        request.headers.get("origin") not in settings.allowed_web_origins
        or request.headers.get("sec-fetch-site") == "cross-site"
    ):
        raise auth_error(
            403, "csrf_failed", "La demande a expiré. Actualisez la page puis réessayez."
        )
    # Une soumission HTML classique peut envoyer des cookies, mais ne correspond
    # pas au contrat JSON de l'API. Le paramètre « charset » reste accepté.
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise auth_error(415, "unsupported_media_type", "Une demande JSON est nécessaire.")
    current = find_session(database, request.cookies.get(settings.auth_cookie_name), now_utc())
    supplied = request.headers.get("x-csrf-token", "")
    # compare_digest attend des chaînes ASCII pour la comparaison à temps constant.
    if (
        current is None
        or not supplied.isascii()
        or not secrets.compare_digest(current.csrf_token, supplied)
    ):
        raise auth_error(
            403, "csrf_failed", "La demande a expiré. Actualisez la page puis réessayez."
        )
    return current


CsrfSession = Annotated[AuthSession, Depends(require_csrf)]


def get_current_user(request: Request, database: Database, settings: AuthSettings) -> User:
    """Identifier le compte actif et vérifié du cookie, puis confirmer son activité.

    La jointure charge le compte et sa session ensemble. populate_existing rafraîchit
    les objets déjà chargés par le contrôle CSRF.
    """
    now = now_utc()
    failure = auth_error(401, "unauthenticated", "Connectez-vous pour accéder à votre espace.")
    raw_token = request.cookies.get(settings.auth_cookie_name)
    if raw_token is None or not TOKEN_PATTERN.fullmatch(raw_token):
        raise failure
    identity = database.execute(
        select(AuthSession, User)
        .join(User, User.id == AuthSession.user_id)
        .where(
            AuthSession.token_hash == token_digest(raw_token),
            User.is_active.is_(True),
            User.email_verified_at.is_not(None),
        )
        .execution_options(populate_existing=True)
    ).one_or_none()
    if identity is None:
        raise failure
    current, user = identity
    if not is_session_valid(current, now):
        raise failure
    # Une révocation concurrente doit bloquer l'UPDATE. Les échéances sont évaluées
    # au même instant de référence que la lecture. La comparaison dans l'UPDATE
    # conserve l'activité la plus récente, même après une écriture concurrente.
    renewed = database.scalars(
        update(AuthSession)
        # L'ORM rafraîchit l'objet avec RETURNING, sans réévaluer les dates en Python.
        .execution_options(synchronize_session=False, populate_existing=True)
        .where(
            AuthSession.id == current.id,
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > now,
            AuthSession.last_seen_at > now - timedelta(seconds=current.idle_seconds),
        )
        .values(
            last_seen_at=case((AuthSession.last_seen_at < now, now), else_=AuthSession.last_seen_at)
        )
        .returning(AuthSession)
    ).one_or_none()
    if renewed is None:
        raise failure
    # RETURNING rafraîchit l'objet partagé avec les autres dépendances : les
    # échéances retournées par /auth/me partent de l'instant confirmé en base.
    database.commit()
    request.state.auth_session = renewed
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_terms_acceptance(database: Database, user: CurrentUser) -> User:
    """Contrôler les CGU à chaque accès métier, même sur une session déjà ouverte."""
    # L'import local évite un cycle entre les services de compte et de CGU.
    from crin_serein.terms.services import acceptance_required

    if acceptance_required(database, user.id):
        raise auth_error(403, "terms_acceptance_required", "Acceptez les CGU pour continuer.")
    return user


AcceptedUser = Annotated[User, Depends(require_terms_acceptance)]


def require_admin(user: CurrentUser) -> User:
    """Contrôler le rôle actuel en base après les contrôles de session habituels.

    Le cookie identifie seulement le compte : une rétrogradation prend effet dès
    la prochaine requête, sans attendre une nouvelle connexion ou un nouveau jeton.
    """
    if user.role != "admin":
        raise auth_error(403, "admin_required", "Cet espace est réservé aux administrateurs.")
    return user


# La gestion des textes doit rester accessible avant la première publication et
# pendant une demande d'accord ; elle conserve le contrôle du rôle administrateur.
TermsAdminUser = Annotated[User, Depends(require_admin)]


def require_accepted_admin(database: Database, user: TermsAdminUser) -> User:
    """Protéger l'administration des comptes avec la même obligation que les carnets."""
    return require_terms_acceptance(database, user)


AdminUser = Annotated[User, Depends(require_accepted_admin)]
