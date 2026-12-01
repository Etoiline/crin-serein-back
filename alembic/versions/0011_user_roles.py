"""Ajouter deux rôles, avec user par défaut pour tous les comptes actuels et futurs.

La migration n'identifie aucun administrateur par email, ordre d'inscription ou
session. L'attribution initiale cible explicitement un compte avec l'outil dédié.

La valeur par défaut conserve des privilèges ordinaires lors d'une inscription comme
lors de l'évolution d'une base existante. Les contraintes limitent les codes stockés ;
la désignation d'un premier administrateur reste une opération explicite d'exploitation.
"""

import sqlalchemy as sa
from alembic import op

revision = "0011_user_roles"
down_revision = "0010_general_reminders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Renseigner les comptes existants et faire respecter les rôles par PostgreSQL."""
    op.add_column(
        "users", sa.Column("role", sa.String(length=5), nullable=False, server_default="user")
    )
    op.create_check_constraint("ck_users_role", "users", "role IN ('admin', 'user')")


def downgrade() -> None:
    """Éviter de retirer silencieusement les droits administrateur existants."""
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM users WHERE role = 'admin'")):
        raise RuntimeError("Les comptes administrateurs empêchent ce retour de migration.")
    op.drop_constraint("ck_users_role", "users", type_="check")
    op.drop_column("users", "role")
