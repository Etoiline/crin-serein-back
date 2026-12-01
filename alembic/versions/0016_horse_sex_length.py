"""Permettre l'enregistrement du code stallion sans modifier les fiches existantes.

Le changement de largeur aligne PostgreSQL sur les huit caractères du code accepté par
l'API. Le sens inverse vérifie les valeurs présentes avant réduction, pour refuser une
troncature d'une fiche d'entier existante.
"""

import sqlalchemy as sa
from alembic import op

revision = "0016_horse_sex_length"
down_revision = "0015_horse_photos"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Élargir le champ pour accepter les huit caractères du code d'un entier."""
    op.alter_column("horses", "sex", existing_type=sa.String(7), type_=sa.String(8))


def downgrade() -> None:
    """Refuser une réduction qui pourrait tronquer le sexe d'un entier enregistré."""
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM horses WHERE length(sex) > 7)")):
        raise RuntimeError("Le retour de migration est impossible tant que des entiers existent.")
    op.alter_column("horses", "sex", existing_type=sa.String(8), type_=sa.String(7))
