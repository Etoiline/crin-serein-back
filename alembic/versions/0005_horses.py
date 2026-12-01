"""Ajouter le carnet chevaux sans modifier les comptes, sessions ou secrets existants.

La table vide est créée par le rôle de migration. Les privilèges par défaut
attribuent les droits CRUD au rôle API ; celui-ci n'acquiert aucun droit DDL.

Les clés étrangères attachent les fiches à l'identité stable de leur responsable. Les
contraintes de naissance conservent le niveau de précision connu, sans transformer une
année seule en date complète lors du stockage.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0005_horses"
down_revision: str | None = "0004_account_security"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Créer les fiches, leur référence au responsable et leurs contraintes."""
    op.create_table(
        "horses",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("birth_date", sa.Date(), nullable=True),
        sa.Column("birth_year", sa.Integer(), nullable=True),
        sa.Column("sex", sa.String(7), nullable=True),
        sa.Column("breed", sa.String(100), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("length(trim(name)) BETWEEN 1 AND 100", name="ck_horses_name_length"),
        sa.CheckConstraint(
            "birth_date IS NULL OR birth_year IS NULL", name="ck_horses_birth_precision"
        ),
        sa.CheckConstraint("birth_year BETWEEN 1 AND 9999", name="ck_horses_birth_year"),
        sa.CheckConstraint("sex IN ('mare', 'gelding', 'stallion')", name="ck_horses_sex"),
        sa.CheckConstraint("length(trim(breed)) BETWEEN 1 AND 100", name="ck_horses_breed_length"),
        sa.CheckConstraint("length(notes) <= 5000", name="ck_horses_notes_length"),
        sa.CheckConstraint("updated_at >= created_at", name="ck_horses_timestamps"),
    )
    op.create_index("ix_horses_owner_id", "horses", ["owner_id"])


def downgrade() -> None:
    """Retirer les fiches uniquement lors d'un retour testé sur une base isolée.

    Ce retour détruit les chevaux enregistrés. Le parcours local ordinaire
    applique seulement upgrade head ; les comptes et sessions restent en place.
    """
    op.drop_table("horses")
