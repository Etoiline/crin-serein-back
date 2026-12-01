"""Ajouter les photos privées sans modifier les fiches existantes.

La contrainte de paire impose la présence simultanée des octets et de leur UUID de
version. Les colonnes restent nulles pour les anciennes fiches ; le downgrade conserve
les chevaux mais retire les photos stockées dans ces colonnes.
"""

import sqlalchemy as sa
from alembic import op

revision = "0015_horse_photos"
down_revision = "0014_demo_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Conserver les pixels en base pour suivre sauvegardes, suppressions et restauration."""
    op.add_column("horses", sa.Column("photo_data", sa.LargeBinary(), nullable=True))
    op.add_column("horses", sa.Column("photo_version", sa.Uuid(), nullable=True))
    op.create_check_constraint(
        "ck_horses_photo_pair", "horses", "(photo_data IS NULL) = (photo_version IS NULL)"
    )


def downgrade() -> None:
    """Retirer les photos en conservant toutes les autres informations des chevaux."""
    op.drop_constraint("ck_horses_photo_pair", "horses", type_="check")
    op.drop_column("horses", "photo_version")
    op.drop_column("horses", "photo_data")
