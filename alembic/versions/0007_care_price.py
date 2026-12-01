"""Ajouter le prix facultatif en euros sans réécrire les soins existants.

Les montants utilisent un décimal exact. Aucun prix par défaut ne transforme
un ancien soin sans montant en soin gratuit ; sa nouvelle colonne reste NULL.

La nullabilité préserve la différence entre un montant inconnu et zéro euro. La
contrainte SQL complète la validation du contrat HTTP ; le retrait de cette colonne lors
d'un downgrade retire aussi les prix qui y ont été renseignés.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0007_care_price"
down_revision: str | None = "0006_care_events"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Ajouter les centimes exacts et refuser les montants négatifs ou non finis."""
    op.add_column("care_events", sa.Column("price", sa.Numeric(10, 2), nullable=True))
    # PostgreSQL accepte NaN dans NUMERIC : une borne maximale finie l'exclut.
    op.create_check_constraint(
        "ck_care_events_price_range", "care_events", "price BETWEEN 0 AND 99999999.99"
    )


def downgrade() -> None:
    """Retirer le prix dans une base de test isolée ; tous les montants seraient perdus."""
    op.drop_constraint("ck_care_events_price_range", "care_events", type_="check")
    op.drop_column("care_events", "price")
