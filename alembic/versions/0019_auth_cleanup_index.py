"""Indexer les sessions révoquées pour la nouvelle purge périodique.

L'index partiel permet de lire les révocations les plus anciennes par lots.
Les sessions encore actives n'ajoutent aucune entrée à cet index.
"""

import sqlalchemy as sa
from alembic import op

revision = "0019_auth_cleanup_index"
down_revision = "0018_care_reminder_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Ajouter l'index dans l'ordre de sélection du lot de révocations."""
    op.create_index(
        "ix_auth_sessions_revoked_at",
        "auth_sessions",
        ["revoked_at", "id"],
        postgresql_where=sa.text("revoked_at IS NOT NULL"),
        sqlite_where=sa.text("revoked_at IS NOT NULL"),
    )


def downgrade() -> None:
    """Retirer l'index en conservant toutes les sessions."""
    op.drop_index("ix_auth_sessions_revoked_at", table_name="auth_sessions")
