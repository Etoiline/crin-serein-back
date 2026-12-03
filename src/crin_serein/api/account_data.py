"""Exposer export et fermeture indépendamment de l'acceptation des nouvelles CGU.

L'export exige une nouvelle preuve du mot de passe et lit un instantané cohérent sur
PostgreSQL. La fermeture confirme d'abord en base la désactivation et la révocation ;
les notifications et l'effacement différé peuvent ensuite reprendre après un arrêt.
"""

from fastapi import APIRouter, BackgroundTasks, Request, Response
from sqlalchemy import func, select

from crin_serein.admin.services import ensure_other_admin, lock_admin_changes
from crin_serein.auth.account_services import lock_account, reauthenticate
from crin_serein.auth.data_export import build_data_export
from crin_serein.auth.data_schemas import (
    AccountDataSummary,
    AccountDeletionInput,
    AccountDeletionView,
    AccountPasswordInput,
)
from crin_serein.auth.deletion import DELETION_DELAY, process_account_deletions
from crin_serein.auth.dependencies import AuthSettings, CsrfSession, CurrentUser, Database
from crin_serein.auth.notifications import require_email_transport
from crin_serein.auth.schemas import ErrorView
from crin_serein.auth.security import as_utc, now_utc
from crin_serein.auth.services import auth_error, limit_ip, revoke_account_access
from crin_serein.care.models import CareEvent
from crin_serein.horses.models import Horse
from crin_serein.reminders.models import CareReminder, GeneralCareReminder

router = APIRouter(
    prefix="/auth",
    tags=["Données et suppression du compte"],
    responses={status: {"model": ErrorView} for status in (401, 403, 409, 415, 422, 429, 503)},
)


@router.get("/account-data", response_model=AccountDataSummary)
def account_data_summary(
    database: Database, user: CurrentUser, settings: AuthSettings
) -> AccountDataSummary:
    """Compter seulement le carnet du compte courant et exposer le contact configuré."""
    horses = select(Horse.id).where(Horse.owner_id == user.id)
    return AccountDataSummary(
        horses=database.scalar(
            select(func.count()).select_from(Horse).where(Horse.owner_id == user.id)
        )
        or 0,
        care_events=database.scalar(
            select(func.count()).select_from(CareEvent).where(CareEvent.horse_id.in_(horses))
        )
        or 0,
        reminders=database.scalar(
            select(func.count()).select_from(CareReminder).where(CareReminder.horse_id.in_(horses))
        )
        or 0,
        general_reminders=database.scalar(
            select(func.count())
            .select_from(GeneralCareReminder)
            .where(GeneralCareReminder.owner_id == user.id)
        )
        or 0,
        support_email=settings.account_support_email,
    )


@router.post(
    "/data-export",
    response_class=Response,
    responses={
        200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}
    },
)
def export_account_data(
    payload: AccountPasswordInput,
    request: Request,
    database: Database,
    settings: AuthSettings,
    csrf: CsrfSession,
    known_user: CurrentUser,
) -> Response:
    """Réauthentifier puis télécharger une archive sans cache ni fichier côté serveur."""
    now = now_utc()
    limit_ip(request, "account-export", 10, 900, now)
    # La dépendance d'identité a confirmé son activité et terminé sa transaction.
    # Cet instantané évite des références orphelines entre plusieurs SELECT d'export.
    if database.get_bind().dialect.name == "postgresql":
        database.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    user, _ = lock_account(database, known_user, csrf, now)
    reauthenticate(request, user, payload.current_password.get_secret_value(), now)
    archive = build_data_export(database, user, now)
    database.commit()
    return Response(
        archive,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="crin-serein-donnees.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/account-deletion", response_model=AccountDeletionView, status_code=202)
def request_account_deletion(
    payload: AccountDeletionInput,
    request: Request,
    response: Response,
    tasks: BackgroundTasks,
    database: Database,
    settings: AuthSettings,
    csrf: CsrfSession,
    known_user: CurrentUser,
) -> AccountDeletionView:
    """Enregistrer ensemble la demande, la désactivation et la révocation de tous les accès."""
    if not payload.confirmed:
        raise auth_error(
            422, "deletion_confirmation_required", "Confirmez la suppression de votre compte."
        )
    require_email_transport(request, settings)
    if not settings.account_jobs_enabled:
        raise auth_error(
            503, "deletion_unavailable", "La suppression est momentanément indisponible."
        )
    now = now_utc()
    limit_ip(request, "account-deletion", 10, 900, now)
    lock_admin_changes(database)
    user, _ = lock_account(database, known_user, csrf, now)
    reauthenticate(request, user, payload.current_password.get_secret_value(), now)
    ensure_other_admin(database, user)
    user.deletion_requested_at = now
    user.deletion_scheduled_at = now + DELETION_DELAY
    user.is_active = False
    revoke_account_access(database, user, now)
    result = AccountDeletionView(
        requested_at=as_utc(now),
        scheduled_at=as_utc(user.deletion_scheduled_at),
        support_email=settings.account_support_email,
    )
    database.commit()
    response.delete_cookie(
        settings.auth_cookie_name,
        path="/",
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="lax",
    )
    # La base garde la demande si l'arrêt interrompt cette première tentative.
    # Le passage périodique reprend les remises échouées et les échéances futures.
    tasks.add_task(
        process_account_deletions,
        request.app.state.database_engine,
        settings,
        request.app.state.email_sender,
    )
    return result
