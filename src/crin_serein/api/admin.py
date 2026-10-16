"""Exposer la consultation des comptes uniquement aux administrateurs authentifiés.

La dépendance AdminUser contrôle chaque requête avant de lire la liste globale.
Cette première étape ne permet aucune modification de compte ou de rôle par HTTP.
"""

from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import func, or_, select
from sqlalchemy.sql.elements import ColumnElement

from crin_serein.admin.schemas import AdminUserView, UserListView
from crin_serein.auth.dependencies import AdminUser, Database
from crin_serein.auth.models import User
from crin_serein.auth.schemas import ErrorView, UserRole

router = APIRouter(
    prefix="/admin",
    tags=["Administration"],
    responses={status: {"model": ErrorView} for status in (401, 403, 422, 503)},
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
