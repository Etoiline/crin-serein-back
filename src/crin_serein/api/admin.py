"""Exposer la consultation et les changements d'accès aux administrateurs authentifiés.

AdminUser protège les lectures ; les modifications ajoutent CSRF et recontrôlent
les droits sous verrou avant de confirmer une transaction.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy import func, or_, select
from sqlalchemy.sql.elements import ColumnElement

from crin_serein.admin.schemas import AdminUserInput, AdminUserView, UserListView
from crin_serein.admin.services import update_user_access
from crin_serein.auth.dependencies import AdminUser, CsrfSession, Database
from crin_serein.auth.models import User
from crin_serein.auth.schemas import ErrorView, UserRole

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
