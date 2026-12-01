"""Ajouter les réglages généraux sans convertir ni perdre les rappels spécifiques existants.

L'unicité porte sur responsable et type, sans dupliquer une ligne par cheval. Les
services calculent l'héritage à la lecture ; le downgrade refuse une table non vide pour
ne pas faire disparaître les réglages communs d'un compte.
"""

import sqlalchemy as sa
from alembic import op

revision = "0010_general_reminders"
down_revision = "0009_automatic_reminders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Garder une règle par responsable et type, partagée avec les chevaux actuels et futurs."""
    op.create_table(
        "general_care_reminders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("care_type_id", sa.Uuid(), nullable=False),
        sa.Column("frequency_interval", sa.Integer(), nullable=False),
        sa.Column("frequency_unit", sa.String(length=6), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "frequency_interval BETWEEN 1 AND 999 AND "
            "frequency_unit IN ('days', 'weeks', 'months', 'years')",
            name="ck_general_care_reminders_frequency",
        ),
        sa.CheckConstraint("updated_at >= created_at", name="ck_general_care_reminders_timestamps"),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["care_type_id"], ["care_types.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_general_care_reminders_owner_type",
        "general_care_reminders",
        ["owner_id", "care_type_id"],
        unique=True,
    )
    op.create_index(
        "ix_general_care_reminders_care_type_id", "general_care_reminders", ["care_type_id"]
    )


def downgrade() -> None:
    """Refuser de perdre les réglages d'un compte lors d'un retour de schéma."""
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM general_care_reminders")):
        raise RuntimeError("Les rappels généraux existants empêchent ce retour de migration.")
    op.drop_table("general_care_reminders")
