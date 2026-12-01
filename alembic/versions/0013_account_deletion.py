"""Programmer la suppression des comptes sans perdre les demandes lors d'un arrêt.

Les comptes existants ne sont pas modifiés. Un retour de schéma est refusé tant
qu'une demande subsiste afin de ne pas oublier une suppression déjà confirmée.

Les échéances et l'état des remises permettent au traitement périodique de reprendre
après redémarrage. Le suivi d'effacement sert aussi à éviter qu'une restauration de
sauvegarde réouvre un compte dont la suppression a déjà été réalisée.
"""

import sqlalchemy as sa
from alembic import op

revision = "0013_account_deletion"
down_revision = "0012_terms_versions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Ajouter les échéances, les remises email et leur contrainte de désactivation."""
    for name in (
        "deletion_requested_at",
        "deletion_scheduled_at",
        "deletion_notice_sent_at",
        "deletion_reminder_sent_at",
        "deletion_retry_at",
    ):
        op.add_column("users", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        "ck_users_deletion_state",
        "users",
        "(deletion_requested_at IS NULL AND deletion_scheduled_at IS NULL "
        "AND deletion_notice_sent_at IS NULL AND deletion_reminder_sent_at IS NULL "
        "AND deletion_retry_at IS NULL) OR "
        "(deletion_requested_at IS NOT NULL AND deletion_scheduled_at IS NOT NULL "
        "AND deletion_scheduled_at > deletion_requested_at AND is_active = false)",
    )
    op.create_index("ix_users_deletion_scheduled_at", "users", ["deletion_scheduled_at"])
    op.create_table(
        "account_erasures",
        sa.Column("user_id", sa.Uuid(), primary_key=True),
        sa.Column("erased_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_account_erasures_expires_at", "account_erasures", ["expires_at"])


def downgrade() -> None:
    """Conserver la trace des demandes tant qu'elles n'ont pas été traitées."""
    if op.get_bind().scalar(
        sa.text("SELECT count(*) FROM users WHERE deletion_requested_at IS NOT NULL")
    ):
        raise RuntimeError(
            "Les suppressions de compte en attente empêchent ce retour de migration."
        )
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM account_erasures")):
        raise RuntimeError("Le registre d'effacement empêche ce retour de migration.")
    op.drop_table("account_erasures")
    op.drop_index("ix_users_deletion_scheduled_at", table_name="users")
    op.drop_constraint("ck_users_deletion_state", "users", type_="check")
    for name in (
        "deletion_retry_at",
        "deletion_reminder_sent_at",
        "deletion_notice_sent_at",
        "deletion_scheduled_at",
        "deletion_requested_at",
    ):
        op.drop_column("users", name)
