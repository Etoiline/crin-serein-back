"""Coordonner les changements administratifs et conserver au moins un accès admin.

Le verrou transactionnel PostgreSQL sérialise les écritures de cette fonctionnalité.
Les comptes puis la session sont relus sous verrou avant tout changement de droit.
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crin_serein.admin.schemas import AdminUserInput
from crin_serein.auth.account_services import lock_account
from crin_serein.auth.models import AuthSession, User
from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error, revoke_account_access

# Identifiant stable réservé à l'administration des comptes, indépendant des UUID.
ADMIN_USERS_LOCK = 0x4352494E41444D


def update_user_access(
    database: Session,
    known_admin: User,
    known_session: AuthSession,
    user_id: UUID,
    payload: AdminUserInput,
) -> User:
    """Contrôler les droits actuels puis enregistrer rôle, état et révocation ensemble."""
    if database.get_bind().dialect.name == "postgresql":
        database.execute(select(func.pg_advisory_xact_lock(ADMIN_USERS_LOCK)))
    # Le même ordre de comptes évite les interblocages lors de modifications croisées.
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
    now = now_utc()
    admin, _ = lock_account(database, known_admin, known_session, now)
    # Une autre opération peut avoir retiré le rôle après la dépendance HTTP.
    if admin.role != "admin":
        raise auth_error(403, "admin_required", "Cet espace est réservé aux administrateurs.")
    target = accounts.get(user_id)
    if target is None:
        raise auth_error(404, "user_not_found", "Cet utilisateur est introuvable.")
    was_admin = target.role == "admin" and target.is_active and target.email_verified_at is not None
    remains_admin = payload.role == "admin" and payload.is_active
    if was_admin and not remains_admin:
        other_admins = database.scalar(
            select(func.count())
            .select_from(User)
            .where(
                User.id != target.id,
                User.role == "admin",
                User.is_active.is_(True),
                User.email_verified_at.is_not(None),
            )
        )
        if not other_admins:
            raise auth_error(
                409, "last_admin_required", "Conservez au moins un administrateur actif et vérifié."
            )
    target.role = payload.role
    target.is_active = payload.is_active
    if not target.is_active:
        # Une réactivation ne doit jamais rendre les anciennes sessions utilisables.
        # Les liens de récupération et changements d'email en attente sont aussi fermés.
        revoke_account_access(database, target, now)
    database.commit()
    database.refresh(target)
    return target
