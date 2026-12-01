"""Créer les rappels sans modifier les comptes, chevaux ou soins existants.

Les fréquences utilisent un nombre entier et une unité, présents ou absents
ensemble. La suppression du cheval retire ses rappels dans la même transaction.

Le rappel porte sa propre échéance, sans devenir une ligne de soin réalisé. Les
contraintes rendent indivisible le couple nombre/unité d'une fréquence, afin qu'une
écriture hors API ne crée pas de réglage partiel.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0008_care_reminders"
down_revision: str | None = "0007_care_price"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Ajouter seulement la table et les index de lecture des prochaines échéances."""
    op.create_table(
        "care_reminders",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("horse_id", sa.Uuid(), nullable=False),
        sa.Column("care_type_id", sa.Uuid(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("frequency_interval", sa.Integer(), nullable=True),
        sa.Column("frequency_unit", sa.String(6), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(frequency_interval IS NULL AND frequency_unit IS NULL) OR "
            "(frequency_interval IS NOT NULL AND frequency_unit IS NOT NULL "
            "AND frequency_interval BETWEEN 1 AND 999 "
            "AND frequency_unit IN ('days', 'weeks', 'months'))",
            name="ck_care_reminders_frequency",
        ),
        sa.CheckConstraint("updated_at >= created_at", name="ck_care_reminders_timestamps"),
        sa.ForeignKeyConstraint(["horse_id"], ["horses.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["care_type_id"], ["care_types.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_care_reminders_horse_due", "care_reminders", ["horse_id", "due_date", "id"])
    op.create_index("ix_care_reminders_care_type_id", "care_reminders", ["care_type_id"])


def downgrade() -> None:
    """Retirer les rappels uniquement lors d'un retour de migration demandé ou d'un test isolé."""
    op.drop_index("ix_care_reminders_care_type_id", table_name="care_reminders")
    op.drop_index("ix_care_reminders_horse_due", table_name="care_reminders")
    op.drop_table("care_reminders")
