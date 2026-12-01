"""Établir le point de départ du suivi des migrations, avant les modèles métier.

Cette révision vide ancre la chaîne Alembic : down_revision=None la désigne comme
origine. Ses deux sens sont volontairement sans opération SQL ; les versions suivantes
décrivent les ajouts métier de manière indépendante.
"""

revision: str = "0001_initialize_backend"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Les tables métier seront ajoutées après la définition de leurs champs."""
    pass


def downgrade() -> None:
    """Ce point de départ ne crée aucune table métier à supprimer."""
    pass
