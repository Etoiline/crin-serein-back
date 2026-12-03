"""Coordonner la demande de récupération et le remplacement confirmé du mot de passe.

Une demande publique conserve une réponse générique et ne ferme aucun accès. La
confirmation consomme la preuve et révoque les accès dans la même transaction, puis
planifie une notification sans secret. Les dépendances HTTP restent dans api/auth.py.
"""

from fastapi import BackgroundTasks, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.notifications import (
    EMAIL_MESSAGE,
    password_reset_confirmation_email,
    password_reset_email,
    queue_email,
    require_email_transport,
)
from crin_serein.auth.schemas import EmailInput, MessageView, SetPasswordInput
from crin_serein.auth.security import hash_password, now_utc, validate_new_password
from crin_serein.auth.services import (
    auth_error,
    consume_token,
    issue_token,
    limit_ip,
    rate_allowed,
    revoke_account_access,
)
from crin_serein.core.config import Settings
from crin_serein.db.session import get_rate_limit_engine


def request_reset(
    payload: EmailInput,
    request: Request,
    tasks: BackgroundTasks,
    database: Session,
    settings: Settings,
) -> MessageView:
    """Préparer le lien d'un compte éligible sans révéler son état ni modifier ses accès."""
    now = now_utc()
    limit_ip(request, "reset-request", 10, 3600, now)
    require_email_transport(request, settings)
    allowed = rate_allowed(
        get_rate_limit_engine(request), "reset:email", payload.email, 3, 3600, now
    )
    user = database.scalar(select(User).where(User.email == payload.email).with_for_update())
    if allowed and user is not None and user.is_active and user.email_verified_at is not None:
        raw = issue_token(database, user, "reset_password", settings.reset_token_seconds, now)
        database.commit()
        queue_email(
            request,
            tasks,
            user.email,
            password_reset_email(settings, raw),
        )
    return MessageView(message=EMAIL_MESSAGE)


def confirm_reset(
    payload: SetPasswordInput,
    request: Request,
    tasks: BackgroundTasks,
    database: Session,
    settings: Settings,
) -> MessageView:
    """Confirmer le nouveau secret et les révocations avant de planifier la notification."""
    now = now_utc()
    limit_ip(request, "consume-token", 30, 900, now)
    require_email_transport(request, settings)
    user = consume_token(database, payload.token.get_secret_value(), "reset_password", now)
    if user.email_verified_at is None:
        raise auth_error(
            400, "invalid_token", "Ce lien est invalide ou a expiré. Demandez un nouveau lien."
        )
    # Comme pour la vérification, un refus de politique à ce stade fait annuler
    # toute la transaction, y compris l'utilisation préparée du lien de récupération.
    try:
        password = validate_new_password(payload.password.get_secret_value(), user.email)
    except ValueError:
        raise auth_error(
            422,
            "weak_password",
            "Choisissez un mot de passe moins courant, sans votre adresse email.",
        ) from None
    user.password_hash = hash_password(password)
    revoke_account_access(database, user, now)
    database.commit()
    queue_email(
        request,
        tasks,
        user.email,
        password_reset_confirmation_email(settings),
    )
    return MessageView(
        message="Votre mot de passe est modifié. Connectez-vous avec le nouveau mot de passe."
    )
