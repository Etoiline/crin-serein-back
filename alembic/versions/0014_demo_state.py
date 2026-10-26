"""Ajouter le repère de restauration, vide tant que la démo n'est pas activée."""

import sqlalchemy as sa
from alembic import op

revision = "0014_demo_state"
down_revision = "0013_account_deletion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Créer uniquement le suivi ; aucune donnée fictive n'entre dans une base normale."""
    op.create_table(
        "demo_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("reset_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_demo_state_singleton"),
    )


def downgrade() -> None:
    """Retirer le repère sans supprimer les comptes ou les carnets."""
    op.drop_table("demo_state")
