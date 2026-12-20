"""Exposer les changements de mot de passe et d'email depuis un compte identifié.

Toutes les écritures exigent session active et CSRF. Le mot de passe actuel est
revérifié avant une nouvelle valeur ou une demande d'adresse. Les deux boîtes
confirment séparément leur preuve avant la modification de l'email ; aucun GET
ne consomme de lien. Les mutations finales invalident les anciens accès et
renouvellent ce navigateur sans repousser son échéance absolue.
La dépendance CSRF précède l'identification pour refuser une origine étrangère
avant que la lecture du compte puisse actualiser l'activité de la session.

Une preuve d'email partielle renvoie l'avancement de la demande, sans annoncer que
l'adresse a changé. La session renouvelée n'est publiée qu'avec la mutation finale, afin
que le navigateur ne conserve pas une identité devenue obsolète.
"""

from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, Request, Response
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from crin_serein.api.auth_responses import AUTH_RESPONSES
from crin_serein.auth.account_services import (
    email_change_view,
    lock_account,
    pending_change,
    reauthenticate,
)
from crin_serein.auth.dependencies import AuthSettings, CsrfSession, CurrentUser, Database
from crin_serein.auth.email_templates import EmailAction, EmailContent
from crin_serein.auth.models import EmailChangeRequest, User
from crin_serein.auth.notifications import (
    EMAIL_MESSAGE,
    email_duration,
    queue_email,
    require_email_transport,
)
from crin_serein.auth.schemas import (
    AuthView,
    EmailChangeConfirmView,
    EmailChangeInput,
    EmailChangeStatusView,
    ErrorView,
    MessageView,
    PasswordChangeInput,
    TokenInput,
)
from crin_serein.auth.security import (
    hash_password,
    new_token,
    now_utc,
    token_digest,
    validate_new_password,
    verify_password,
)
from crin_serein.auth.services import (
    auth_error,
    auth_view,
    create_session,
    limit_ip,
    rate_allowed,
    revoke_account_access,
)
from crin_serein.db.session import get_rate_limit_engine

router = APIRouter(prefix="/auth", tags=["Sécurité du compte"], responses=AUTH_RESPONSES)


@router.post("/password/change", response_model=AuthView)
def change_password(
    payload: PasswordChangeInput,
    request: Request,
    response: Response,
    tasks: BackgroundTasks,
    database: Database,
    settings: AuthSettings,
    known_session: CsrfSession,
    known_user: CurrentUser,
) -> AuthView:
    """Changer le secret après réauthentification, puis conserver une session renouvelée.

    La limite absolue et l'option persistante proviennent de la session précédente.
    Les autres navigateurs et tous les anciens liens sont fermés au même commit,
    y compris un changement d'email en attente. Un échec ne modifie aucun secret.
    """
    now = now_utc()
    limit_ip(request, "account-password", 30, 900, now)
    require_email_transport(request, settings)
    user, current = lock_account(database, known_user, known_session, now)
    reauthenticate(request, user, payload.current_password.get_secret_value(), now)
    try:
        password = validate_new_password(payload.password.get_secret_value(), user.email)
    except ValueError:
        raise auth_error(
            422,
            "weak_password",
            "Choisissez un mot de passe moins courant, sans votre adresse email.",
        ) from None
    assert user.password_hash is not None
    if verify_password(password, user.password_hash):
        raise auth_error(
            422, "password_unchanged", "Choisissez un mot de passe différent du précédent."
        )
    remember, expires, idle = current.remember_me, current.expires_at, current.idle_seconds
    user.password_hash = hash_password(password)
    revoke_account_access(database, user, now)
    replacement = create_session(
        database, settings, response, now, user, remember, absolute_expires_at=expires
    )
    # Conserver aussi la durée d'inactivité enregistrée, même si l'environnement
    # a été reconfiguré depuis la création de la session précédente.
    replacement.idle_seconds = idle
    database.commit()
    queue_email(
        request,
        tasks,
        user.email,
        EmailContent(
            subject="Votre mot de passe Crin Serein a été modifié",
            heading="Votre mot de passe est modifié.",
            preview="Votre nouveau mot de passe est actif.",
            paragraphs=(
                "Votre mot de passe a été modifié. Les autres connexions "
                "et les anciens liens ont été fermés.",
                "Vous restez connecté sur le navigateur utilisé pour cette modification.",
            ),
            action=EmailAction("Ouvrir mon compte", f"{settings.public_web_url}/mon-compte"),
            notice="Si vous n'avez pas demandé cette modification, "
            "demandez une récupération depuis Crin Serein.",
        ),
    )
    return auth_view(user, replacement, database)


@router.get("/email-change", response_model=EmailChangeStatusView)
def email_change_status(database: Database, user: CurrentUser) -> EmailChangeStatusView:
    """Afficher la demande du propriétaire, sans révéler de jeton ou d'autre compte."""
    change = pending_change(database, user, now_utc())
    return EmailChangeStatusView(pending=email_change_view(change) if change else None)


@router.post("/email-change/request", response_model=MessageView, status_code=202)
def request_email_change(
    payload: EmailChangeInput,
    request: Request,
    tasks: BackgroundTasks,
    database: Database,
    settings: AuthSettings,
    known_session: CsrfSession,
    known_user: CurrentUser,
) -> MessageView:
    """Préparer deux preuves après mot de passe actuel, sans changer l'adresse active.

    Une nouvelle demande autorisée remplace la précédente. Le quota par compte
    limite les notifications ; celui de destination limite les sollicitations
    croisées. Même une adresse déjà utilisée garde la réponse et l'état génériques,
    mais ne reçoit aucun lien susceptible de solliciter son propriétaire.
    """
    now = now_utc()
    limit_ip(request, "account-email-request", 10, 3600, now)
    require_email_transport(request, settings)
    user, _ = lock_account(database, known_user, known_session, now)
    reauthenticate(request, user, payload.current_password.get_secret_value(), now)
    if payload.email == user.email:
        raise auth_error(
            422, "email_unchanged", "Choisissez une adresse différente de l'adresse actuelle."
        )
    if not rate_allowed(
        get_rate_limit_engine(request), "email-change:user", str(user.id), 3, 3600, now
    ):
        raise auth_error(429, "rate_limited", "Trop de demandes. Réessayez plus tard.", 3600)
    target_allowed = rate_allowed(
        get_rate_limit_engine(request), "email-change:target", payload.email, 3, 3600, now
    )
    available = database.scalar(select(User.id).where(User.email == payload.email)) is None
    # Remplacer seulement les demandes encore actives du compte ; les anciennes sont purgées à part.
    database.execute(
        update(EmailChangeRequest)
        .execution_options(synchronize_session="fetch")
        .where(
            EmailChangeRequest.user_id == user.id,
            EmailChangeRequest.completed_at.is_(None),
            EmailChangeRequest.cancelled_at.is_(None),
            EmailChangeRequest.expires_at > now,
        )
        .values(cancelled_at=now)
    )
    old_raw, new_raw = new_token(), new_token()
    database.add(
        EmailChangeRequest(
            user_id=user.id,
            old_email=user.email,
            new_email=payload.email,
            old_token_hash=token_digest(old_raw),
            new_token_hash=token_digest(new_raw),
            created_at=now,
            expires_at=now + timedelta(seconds=settings.email_change_token_seconds),
        )
    )
    database.commit()
    duration = email_duration(settings.email_change_token_seconds)
    queue_email(
        request,
        tasks,
        user.email,
        EmailContent(
            subject="Confirmez votre ancienne adresse Crin Serein",
            heading="Confirmez votre adresse actuelle.",
            preview="Votre accord est nécessaire pour changer l'email de votre compte.",
            paragraphs=(
                f"Un changement de votre adresse vers {payload.email} a été demandé.",
                "Confirmez depuis cette ancienne boîte. Les deux boîtes doivent confirmer "
                "avant que votre adresse de connexion change.",
                "Connectez-vous au compte concerné avant d'ouvrir le lien.",
            ),
            action=EmailAction(
                "Confirmer mon adresse actuelle",
                f"{settings.public_web_url}/mon-compte/confirmer-email#token={old_raw}",
            ),
            expires_in=duration,
            notice="Si vous n'avez rien demandé, ne confirmez pas et annulez "
            "la demande depuis votre compte.",
        ),
    )
    if available and target_allowed:
        queue_email(
            request,
            tasks,
            payload.email,
            EmailContent(
                subject="Confirmez votre nouvelle adresse Crin Serein",
                heading="Confirmez votre nouvelle adresse.",
                preview="Confirmez la nouvelle adresse choisie pour votre compte.",
                paragraphs=(
                    "Confirmez cette nouvelle adresse pour votre compte Crin Serein.",
                    "Les deux boîtes doivent confirmer avant que votre adresse "
                    "de connexion change.",
                    "Connectez-vous au compte concerné avant d'ouvrir le lien.",
                ),
                action=EmailAction(
                    "Confirmer ma nouvelle adresse",
                    f"{settings.public_web_url}/mon-compte/confirmer-email#token={new_raw}",
                ),
                expires_in=duration,
                notice="Si vous n'avez rien demandé, ignorez ce message.",
            ),
        )
    return MessageView(message=EMAIL_MESSAGE)


@router.post("/email-change/cancel", response_model=MessageView)
def cancel_email_change(
    request: Request, database: Database, known_session: CsrfSession, known_user: CurrentUser
) -> MessageView:
    """Annuler seulement les demandes du compte sans modifier ses coordonnées.

    L'action exige session et CSRF, mais ne crée aucun accès ni nouveau secret.
    Les liens déjà envoyés restent invalides après cette annulation explicite.
    """
    now = now_utc()
    limit_ip(request, "account-email-cancel", 30, 900, now)
    user, _ = lock_account(database, known_user, known_session, now)
    database.execute(
        update(EmailChangeRequest)
        .execution_options(synchronize_session="fetch")
        .where(
            EmailChangeRequest.user_id == user.id,
            EmailChangeRequest.completed_at.is_(None),
            EmailChangeRequest.cancelled_at.is_(None),
        )
        .values(cancelled_at=now)
    )
    database.commit()
    return MessageView(message="Votre demande de changement d'email est annulée.")


@router.post(
    "/email-change/confirm",
    response_model=EmailChangeConfirmView,
    responses={409: {"model": ErrorView, "description": "Changement d'adresse indisponible"}},
)
def confirm_email_change(
    payload: TokenInput,
    request: Request,
    response: Response,
    tasks: BackgroundTasks,
    database: Database,
    settings: AuthSettings,
    known_session: CsrfSession,
    known_user: CurrentUser,
) -> EmailChangeConfirmView:
    """Consommer une preuve du propriétaire et appliquer l'adresse après les deux.

    Le verrou de compte sérialise les confirmations, les nouvelles demandes et les
    changements de mot de passe. L'unicité SQL de users.email tranche aussi une
    concurrence entre deux comptes distincts. Tout refus annule la transaction,
    sans fermer les sessions ou modifier l'adresse pour une opération incomplète.
    """
    now = now_utc()
    limit_ip(request, "account-email-confirm", 30, 900, now)
    require_email_transport(request, settings)
    user, current = lock_account(database, known_user, known_session, now)
    digest = token_digest(payload.token.get_secret_value())
    change = database.scalar(
        select(EmailChangeRequest)
        .where(
            EmailChangeRequest.user_id == user.id,
            EmailChangeRequest.old_email == user.email,
            EmailChangeRequest.cancelled_at.is_(None),
            EmailChangeRequest.completed_at.is_(None),
            EmailChangeRequest.expires_at > now,
            (EmailChangeRequest.old_token_hash == digest)
            | (EmailChangeRequest.new_token_hash == digest),
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    failure = auth_error(
        400, "invalid_token", "Ce lien est invalide ou a expiré. Demandez un nouveau lien."
    )
    if change is None:
        raise failure
    if change.old_token_hash == digest:
        if change.old_confirmed_at is not None:
            raise failure
        change.old_confirmed_at = now
    else:
        if change.new_confirmed_at is not None:
            raise failure
        change.new_confirmed_at = now
    if change.old_confirmed_at is None or change.new_confirmed_at is None:
        database.commit()
        return EmailChangeConfirmView(
            completed=False, pending=email_change_view(change), session=None
        )
    unavailable = auth_error(
        409,
        "email_change_unavailable",
        "Le changement ne peut pas être appliqué. Demandez un nouveau lien.",
    )
    if (
        database.scalar(select(User.id).where(User.email == change.new_email, User.id != user.id))
        is not None
    ):
        raise unavailable
    old_email = user.email
    remember, expires, idle = current.remember_me, current.expires_at, current.idle_seconds
    user.email = change.new_email
    user.email_verified_at = now
    change.completed_at = now
    try:
        # L'autoflush du service écrit aussi la nouvelle adresse : une collision
        # tardive reste couverte jusqu'au commit, avec annulation de tous les effets.
        revoke_account_access(database, user, now)
        replacement = create_session(
            database, settings, response, now, user, remember, absolute_expires_at=expires
        )
        replacement.idle_seconds = idle
        database.commit()
    except IntegrityError:
        database.rollback()
        raise unavailable from None
    for recipient in (old_email, user.email):
        queue_email(
            request,
            tasks,
            recipient,
            EmailContent(
                subject="Votre adresse Crin Serein a été modifiée",
                heading="Votre nouvelle adresse est active.",
                preview="Le changement de votre adresse email est terminé.",
                paragraphs=(
                    "Votre adresse de connexion a été modifiée après confirmation des deux boîtes.",
                    "Les autres connexions et les anciens liens ont été fermés.",
                    f"Vous pouvez désormais vous connecter avec {user.email}.",
                ),
                action=EmailAction("Ouvrir Crin Serein", f"{settings.public_web_url}/mon-compte"),
                notice="Si vous ne reconnaissez pas cette modification, "
                "demandez une récupération depuis Crin Serein.",
            ),
        )
    return EmailChangeConfirmView(
        completed=True, pending=None, session=auth_view(user, replacement, database)
    )
