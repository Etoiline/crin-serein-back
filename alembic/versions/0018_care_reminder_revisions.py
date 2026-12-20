"""Donner une révision aux soins et aux deux types de réglage de rappel.

Chaque ligne existante reçoit son identifiant comme première révision. Les
créations et enregistrements suivants produisent un UUID neuf.
"""

import sqlalchemy as sa
from alembic import op

revision = "0018_care_reminder_revisions"
down_revision = "0017_horse_revision"
branch_labels = None
depends_on = None

TABLES = ("care_events", "care_reminders", "general_care_reminders")


def upgrade() -> None:
    """Initialiser les lignes existantes avant d'exiger une révision."""
    for name in TABLES:
        op.add_column(name, sa.Column("revision", sa.Uuid(), nullable=True))
        table = sa.table(name, sa.column("id", sa.Uuid()), sa.column("revision", sa.Uuid()))
        op.execute(table.update().values(revision=table.c.id))
        op.alter_column(name, "revision", existing_type=sa.Uuid(), nullable=False)


def downgrade() -> None:
    """Retirer les révisions et conserver les soins et leurs réglages."""
    for name in reversed(TABLES):
        op.drop_column(name, "revision")
