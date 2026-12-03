"""Définir les dépendances FastAPI communes aux routes d'authentification.

FastAPI résout ces dépendances avant d'appeler la route et réutilise la même
session SQLAlchemy pour une requête. CSRF protège les écritures, y compris les
formulaires publics ; CurrentUser identifie le compte autorisé pour les lectures
privées et les contrôles de propriété des données métier.

Les alias typés rendent les prérequis visibles dans la signature des routes.
L'identification, le rôle administrateur et l'accord aux CGU sont des contrôles
distincts : les parcours de sécurité et de sortie du compte gardent leurs propres
prérequis.
"""

import secrets
from datetime import timedelta
from typing import Annotated, cast

from fastapi import Depends, Request
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from crin_serein.auth.models import AuthSession, User
from crin_serein.auth.security import TOKEN_PATTERN, now_utc, token_digest
from crin_serein.auth.services import auth_error, find_session, is_session_valid
from crin_serein.core.config import Settings
from crin_serein.db.session import get_session

Database = Annotated[Session, Depends(get_session)]


def get_auth_settings(request: Request) -> Settings:
    """Lire les réglages attachés à cette instance d'application.

    create_app injecte une configuration propre à son environnement. Les tests
    peuvent donc utiliser plusieurs applications sans partager les réglages
    globaux d'un autre processus ou les secrets de l'installation locale.
    """
    return cast(Settings, request.app.state.settings)


AuthSettings = Annotated[Settings, Depends(get_auth_settings)]


def require_csrf(request: Request, database: Database, settings: AuthSettings) -> AuthSession:
    """Autoriser une écriture seulement depuis le navigateur et son contexte CSRF.

    Les trois contrôles sont complémentaires : origine explicitement autorisée,
    corps JSON et jeton égal à celui de la session portée par le cookie. La session
    peut être anonyme, car l'inscription et la connexion doivent aussi être
    protégées. Cette dépendance ne prolonge pas l'activité et ne valide pas un
    compte ; les routes privées ajoutent CurrentUser lorsque nécessaire.
    """
    # Comparer l'origine complète évite d'autoriser un sous-domaine ou un port par
    # simple ressemblance. Fetch Metadata apporte un refus supplémentaire lorsqu'un
    # navigateur indique explicitement un contexte provenant d'un autre site.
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
    # compare_digest évite une comparaison sensible à la première différence.
    # L'ASCII est contrôlé au préalable car cette fonction attend des chaînes ASCII.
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
    """Identifier un compte actif et vérifié, puis enregistrer son activité.

    Le cookie est validé en base : aucun user_id fourni par le client ne donne de
    droit. Tous les refus renvoient le même code unauthenticated. L'activité est
    écrite avec des prédicats SQL qui recontrôlent la validité de la session, puis
    confirmée avant la route. Le responsable provient du User lu dans cette requête.
    Une jointure charge compte et session ensemble ; populate_existing empêche de
    réutiliser un état ORM antérieur, notamment après la dépendance CSRF d'un POST.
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
    # La session peut être révoquée entre sa lecture et cette écriture, par exemple
    # par une récupération dans un autre navigateur. Les prédicats sont réévalués
    # par PostgreSQL au moment de l'UPDATE ; aucune session expirée n'est réactivée.
    # Seul last_seen_at change : la durée absolue ne peut jamais être repoussée.
    touched = database.execute(
        update(AuthSession)
        .execution_options(synchronize_session="fetch")
        .where(
            AuthSession.id == current.id,
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > now,
            AuthSession.last_seen_at > now - timedelta(seconds=current.idle_seconds),
        )
        .values(last_seen_at=now)
        .returning(AuthSession.id)
    ).scalar_one_or_none()
    if touched is None:
        raise failure
    # Confirmer l'activité rend la nouvelle limite d'inactivité visible aux autres
    # workers. Pour GET/HEAD, la session de requête conserve ces objets après commit :
    # /me et les gardes n'ont pas à les recharger. Les écritures gardent l'expiration
    # ORM habituelle et leurs relectures sous verrou restent obligatoires.
    database.commit()
    request.state.auth_session = current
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
