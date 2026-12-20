"""Coordonner la préparation CSRF, la connexion et la fermeture d'une session.

Les routes imposent leurs dépendances avant l'appel. Ces parcours conservent les
quotas autonomes, la réservation Argon2 et les relectures sous verrou ; ils confirment
les changements SQL avant de retourner la vue ou de terminer la déconnexion.
"""

from fastapi import Request, Response
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from crin_serein.auth.models import AuthSession, User
from crin_serein.auth.schemas import AuthView, CsrfView, LoginInput
from crin_serein.auth.security import (
    dummy_password_hash,
    hash_password,
    now_utc,
    password_hasher,
    password_processing,
    verify_password,
)
from crin_serein.auth.services import (
    auth_error,
    auth_view,
    create_session,
    find_session,
    limit_ip,
    rate_allowed,
    revoke_session,
)
from crin_serein.core.config import Settings
from crin_serein.db.session import get_rate_limit_engine
from crin_serein.demo.access import DEMO_EMAIL


def prepare_csrf(
    request: Request, response: Response, database: Session, settings: Settings
) -> CsrfView:
    """Réutiliser le contexte valable ou confirmer un contexte anonyme avec son cookie."""
    now = now_utc()
    limit_ip(request, "csrf", 60, 60, now)
    current = find_session(database, request.cookies.get(settings.auth_cookie_name), now)
    if current is None:
        current = create_session(database, settings, response, now)
        database.commit()
    return CsrfView(csrf_token=current.csrf_token)


def login(
    payload: LoginInput,
    request: Request,
    response: Response,
    database: Session,
    settings: Settings,
    csrf_session: AuthSession,
) -> AuthView:
    """Vérifier le secret puis relire le compte sous verrou avant de confirmer la session."""
    now = now_utc()
    limit_ip(request, "login", 30, 900, now)
    # Le compte démo est partagé : son quota email ne doit pas bloquer tous les
    # visiteurs après dix essais. Le quota par adresse IP reste toujours actif.
    if not settings.demo_mode and not rate_allowed(
        get_rate_limit_engine(request), "login:email", payload.email, 10, 900, now
    ):
        raise auth_error(429, "rate_limited", "Trop de tentatives. Réessayez plus tard.", 900)
    failure = auth_error(401, "invalid_credentials", "Adresse email ou mot de passe incorrect.")
    # Réserver avant la lecture du compte garde le refus de capacité
    # indépendant de l'existence de l'adresse. Les quotas sont déjà confirmés.
    with password_processing():
        # Une lecture MVCC sans verrou n'attend pas un export ni un envoi SMTP.
        # La preuve sera recontrôlée sous verrou après libération de la capacité.
        user = database.scalar(select(User).where(User.email == payload.email))
        # Une empreinte provisoire d'un ancien compte en attente reste inutilisable.
        encoded = (
            user.password_hash
            if user is not None
            and user.email_verified_at is not None
            and user.password_hash is not None
            else dummy_password_hash
        )
        valid = verify_password(payload.password.get_secret_value(), encoded)
        if (
            not valid
            or (settings.demo_mode and payload.email != DEMO_EMAIL)
            or user is None
            or not user.is_active
            or user.email_verified_at is None
            or user.password_hash is None
        ):
            raise failure
        user_id = user.id
        # Faire évoluer les paramètres au succès, dans la même réservation Argon2.
        replacement_hash = (
            hash_password(payload.password.get_secret_value())
            if password_hasher.check_needs_rehash(encoded)
            else None
        )

    try:
        # NOWAIT ne laisse pas non plus s'accumuler des connexions SQL et threads
        # derrière le même compte. Ce refus n'arrive qu'après preuve du mot de passe.
        user = database.scalar(
            select(User)
            .where(User.id == user_id)
            .execution_options(populate_existing=True)
            .with_for_update(nowait=True)
        )
    except OperationalError as error:
        if getattr(error.orig, "sqlstate", None) != "55P03":
            raise
        database.rollback()
        raise auth_error(
            503, "account_busy", "Une opération est en cours sur ce compte. Réessayez.", 1
        ) from None
    # Le compte peut avoir changé pendant Argon2 : une récupération, une fermeture
    # ou un changement d'email ne doit jamais être annulé par une preuve devenue ancienne.
    if (
        user is None
        or user.email != payload.email
        or not user.is_active
        or user.email_verified_at is None
        or user.password_hash != encoded
    ):
        raise failure
    if replacement_hash is not None:
        user.password_hash = replacement_hash
    current = create_session(
        database, settings, response, now_utc(), user, payload.remember_me, csrf_session
    )
    database.commit()
    return auth_view(user, current, database)


def logout(
    response: Response, database: Session, settings: Settings, csrf_session: AuthSession
) -> None:
    """Confirmer la révocation de ce navigateur avant de retirer son cookie."""
    revoke_session(database, csrf_session.id, now_utc())
    database.commit()
    response.delete_cookie(
        settings.auth_cookie_name,
        path="/",
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="lax",
    )
