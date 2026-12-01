"""Coordonner les changements privés de coordonnées avec leurs verrous SQL.

La session a été contrôlée par les dépendances HTTP, mais une récupération peut
intervenir entre ce contrôle et la mutation. Ces fonctions relisent le compte et
la session sous verrou, dans cet ordre, avant de comparer le mot de passe actuel
ou de consommer une preuve. La route garde la responsabilité du commit final.

L'ordre compte puis session doit rester commun aux opérations concurrentes pour limiter
les interblocages. Une réauthentification échouée ne doit modifier ni les coordonnées ni
les preuves en attente.
"""

from datetime import datetime, timedelta

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from crin_serein.auth.models import AuthSession, EmailChangeRequest, User
from crin_serein.auth.schemas import EmailChangeView
from crin_serein.auth.security import as_utc, verify_password
from crin_serein.auth.services import auth_error, rate_allowed
from crin_serein.db.session import get_rate_limit_engine


def lock_account(
    database: Session, known_user: User, known_session: AuthSession, now: datetime
) -> tuple[User, AuthSession]:
    """Relire l'état actuel avant une action sensible, même après une autre transaction.

    populate_existing remplace les valeurs ORM éventuellement mises en cache avant
    l'attente du verrou. Le compte précède toujours la session pour coordonner ce
    parcours avec connexion et récupération. Une session révoquée ou expirée entre
    les dépendances et cette lecture est refusée, sans reprendre un accès ancien.
    """
    failure = auth_error(401, "unauthenticated", "Connectez-vous pour accéder à votre espace.")
    user = database.scalar(
        select(User)
        .where(User.id == known_user.id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if (
        user is None
        or not user.is_active
        or user.email_verified_at is None
        or user.password_hash is None
    ):
        raise failure
    current = database.scalar(
        select(AuthSession)
        .where(AuthSession.id == known_session.id, AuthSession.user_id == user.id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if (
        current is None
        or current.revoked_at is not None
        or as_utc(current.expires_at) <= now
        or as_utc(current.last_seen_at) + timedelta(seconds=current.idle_seconds) <= now
    ):
        raise failure
    return user, current


def reauthenticate(request: Request, user: User, password: str, now: datetime) -> None:
    """Comparer le mot de passe actuel après le verrou et compter tous les essais.

    Le quota lié à l'UUID s'applique aussi en changeant d'adresse IP. Son commit
    indépendant conserve un refus même si la mutation principale est annulée.
    Le texte n'affiche jamais le secret ; seuls les propriétaires déjà identifiés
    peuvent atteindre ce contrôle de réauthentification.
    """
    if not rate_allowed(
        get_rate_limit_engine(request), "account-reauth:user", str(user.id), 10, 900, now
    ):
        raise auth_error(429, "rate_limited", "Trop de tentatives. Réessayez plus tard.", 900)
    assert user.password_hash is not None
    if not verify_password(password, user.password_hash):
        raise auth_error(403, "current_password_incorrect", "Le mot de passe actuel est incorrect.")


def pending_change(database: Session, user: User, now: datetime) -> EmailChangeRequest | None:
    """Lire la demande valable de ce compte, sans exposer les demandes d'un autre.

    Une adresse déjà changée rend son ancien instantané obsolète. Les lignes expirées,
    annulées ou terminées restent inutilisables et ne sont pas affichées au web.
    """
    return database.scalar(
        select(EmailChangeRequest)
        .where(
            EmailChangeRequest.user_id == user.id,
            EmailChangeRequest.old_email == user.email,
            EmailChangeRequest.cancelled_at.is_(None),
            EmailChangeRequest.completed_at.is_(None),
            EmailChangeRequest.expires_at > now,
        )
        .order_by(EmailChangeRequest.created_at.desc())
        .limit(1)
    )


def email_change_view(change: EmailChangeRequest) -> EmailChangeView:
    """Construire l'avancement public du seul propriétaire, sans secret de lien."""
    return EmailChangeView(
        new_email=change.new_email,
        expires_at=as_utc(change.expires_at),
        old_email_confirmed=change.old_confirmed_at is not None,
        new_email_confirmed=change.new_confirmed_at is not None,
    )
