"""Donner aux fiches chevaux une révision pour protéger leurs modifications.

L'identifiant de chaque fiche existante fournit sa première révision. Les
créations et mises à jour suivantes produisent un UUID de révision neuf.
"""

import sqlalchemy as sa
from alembic import op

revision = "0017_horse_revision"
down_revision = "0016_horse_sex_length"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Initialiser les fiches existantes avant d'exiger la révision en base."""
    op.add_column("horses", sa.Column("revision", sa.Uuid(), nullable=True))
    op.execute("UPDATE horses SET revision = id")
    op.alter_column("horses", "revision", existing_type=sa.Uuid(), nullable=False)


def downgrade() -> None:
    """Retirer le marqueur de révision et conserver les fiches et leurs photos."""
    op.drop_column("horses", "revision")
