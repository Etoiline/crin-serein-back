"""Exposer la consultation et les changements d'accès aux administrateurs authentifiés.

AdminUser protège les lectures ; les modifications ajoutent CSRF et recontrôlent
les droits sous verrou avant de confirmer une transaction.

Les filtres sont appliqués avant le comptage et la pagination de la liste. Une
activation, une rétrogradation ou une annulation de suppression passe par les services
dédiés, pour ne pas contourner les règles de conservation des accès.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.sql.elements import ColumnElement

from crin_serein.admin.schemas import AdminUserInput, AdminUserView, UserListView
from crin_serein.admin.services import lock_admin_changes, update_user_access
from crin_serein.auth.account_services import lock_account
from crin_serein.auth.dependencies import AdminUser, AuthSettings, CsrfSession, Database
from crin_serein.auth.email_templates import EmailContent
from crin_serein.auth.models import User
from crin_serein.auth.notifications import queue_email
from crin_serein.auth.schemas import ErrorView, UserRole
from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error

router = APIRouter(
    prefix="/admin",
    tags=["Administration"],
    responses={status: {"model": ErrorView} for status in (401, 403, 404, 409, 415, 422, 503)},
)


@router.get("/users", response_model=UserListView)
def list_users(
    database: Database,
    admin: AdminUser,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    role: Annotated[UserRole | None, Query()] = None,
    q: Annotated[str, Query(max_length=200, pattern=r"^[^\x00]*$")] = "",
) -> UserListView:
    """Filtrer tous les comptes avant comptage et pagination, avec un ordre stable."""
    conditions: list[ColumnElement[bool]] = []
    if role is not None:
        conditions.append(User.role == role)
    # Chaque mot peut figurer dans le pseudo ou l'email, sans distinction de casse.
    # Les paramètres liés et autoescape gardent %, _ et / comme du texte littéral.
    for word in dict.fromkeys(q.lower().split()):
        conditions.append(
            or_(
                func.lower(func.coalesce(User.display_name, "")).contains(word, autoescape=True),
                func.lower(User.email).contains(word, autoescape=True),
            )
        )
    total = database.scalar(select(func.count()).select_from(User).where(*conditions)) or 0
    users = database.scalars(
        select(User)
        .where(*conditions)
        .order_by(User.created_at.desc(), User.id)
        .offset(offset)
        .limit(limit)
    )
    return UserListView(
        items=[AdminUserView.model_validate(user) for user in users],
        total=total,
        offset=offset,
        limit=limit,
    )


@router.put("/users/{user_id}", response_model=AdminUserView)
def update_user(
    user_id: UUID,
    payload: AdminUserInput,
    database: Database,
    csrf: CsrfSession,
    admin: AdminUser,
) -> AdminUserView:
    """Changer le rôle et l'état du compte, avec confirmation après le commit."""
    return AdminUserView.model_validate(update_user_access(database, admin, csrf, user_id, payload))


@router.post("/users/{user_id}/deletion/cancel", response_model=AdminUserView)
def cancel_user_deletion(
    user_id: UUID,
    request: Request,
    tasks: BackgroundTasks,
    database: Database,
    settings: AuthSettings,
    csrf: CsrfSession,
    known_admin: AdminUser,
) -> AdminUserView:
    """Annuler après vérification du mail reçu par le support, tant que le compte existe.

    Le bouton administratif ne vérifie pas lui-même une boîte email : l'opérateur
    doit traiter une demande authentifiée. Un verrou décide entre purge et annulation.
    Les sessions et liens révoqués restent fermés ; une connexion neuve est nécessaire.
    """
    lock_admin_changes(database)
    accounts = {
        user.id: user
        for user in database.scalars(
            select(User)
            .where(User.id.in_({known_admin.id, user_id}))
            .order_by(User.id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
    }
    admin, _ = lock_account(database, known_admin, csrf, now_utc())
    if admin.role != "admin":
        raise auth_error(403, "admin_required", "Cet espace est réservé aux administrateurs.")
    target = accounts.get(user_id)
    if target is None:
        raise auth_error(404, "user_not_found", "Cet utilisateur est introuvable.")
    if target.deletion_requested_at is None:
        raise auth_error(
            409, "deletion_not_pending", "Ce compte n'a pas de suppression programmée."
        )
    target.deletion_requested_at = None
    target.deletion_scheduled_at = None
    target.deletion_notice_sent_at = None
    target.deletion_reminder_sent_at = None
    target.deletion_retry_at = None
    target.is_active = True
    database.commit()
    database.refresh(target)
    queue_email(
        request,
        tasks,
        target.email,
        EmailContent(
            subject="Suppression de votre compte Crin Serein annulée",
            heading="Votre compte est conservé.",
            preview="Votre demande de suppression a été annulée par le support.",
            paragraphs=(
                "La suppression programmée a été annulée et vos données sont conservées.",
                "Vous pouvez vous connecter à nouveau avec votre mot de passe.",
            ),
            notice="Si vous n'avez pas demandé cette annulation, "
            f"contactez {settings.account_support_email}.",
        ),
    )
    return AdminUserView.model_validate(target)
