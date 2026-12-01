# Décrire une révision Alembic et les opérations de schéma associées.
#
# Ce gabarit produit le squelette des futures révisions, pas une migration à exécuter
# directement. Compléter le message et relire upgrade/downgrade après génération ; les
# opérations historiques doivent rester autonomes par rapport aux modèles qui évolueront
# ensuite.
"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

revision: str = ${repr(up_revision)}
down_revision: str | Sequence[str] | None = ${repr(down_revision)}
branch_labels: str | Sequence[str] | None = ${repr(branch_labels)}
depends_on: str | Sequence[str] | None = ${repr(depends_on)}


def upgrade() -> None:
    """Appliquer les changements de schéma décrits par cette migration."""
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    """Annuler les changements de schéma décrits par cette migration."""
    ${downgrades if downgrades else "pass"}
