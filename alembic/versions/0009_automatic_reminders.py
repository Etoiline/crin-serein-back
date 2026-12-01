"""Étendre les rappels existants avec un calcul depuis le dernier soin et l'unité année.

Les rappels déjà enregistrés gardent leur date et leur fréquence. Une règle
automatique unique par cheval et type conserve uniquement ses paramètres.

L'index unique partiel vise seulement les règles automatiques et laisse plusieurs
échéances ponctuelles possibles. Le downgrade refuse les règles automatiques et
annuelles, car l'ancien schéma ne peut pas les représenter fidèlement.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0009_automatic_reminders"
down_revision: str | None = "0008_care_reminders"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Autoriser les dates dérivées et les années sans modifier les rappels manuels."""
    op.add_column(
        "care_reminders",
        sa.Column("automatic", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.alter_column("care_reminders", "due_date", existing_type=sa.Date(), nullable=True)
    op.drop_constraint("ck_care_reminders_frequency", "care_reminders", type_="check")
    op.create_check_constraint(
        "ck_care_reminders_frequency",
        "care_reminders",
        "(frequency_interval IS NULL AND frequency_unit IS NULL) OR "
        "(frequency_interval IS NOT NULL AND frequency_unit IS NOT NULL "
        "AND frequency_interval BETWEEN 1 AND 999 "
        "AND frequency_unit IN ('days', 'weeks', 'months', 'years'))",
    )
    op.create_check_constraint(
        "ck_care_reminders_schedule",
        "care_reminders",
        "(automatic = false AND due_date IS NOT NULL) OR "
        "(automatic = true AND due_date IS NULL AND frequency_interval IS NOT NULL "
        "AND frequency_unit IS NOT NULL)",
    )
    op.create_index(
        "uq_care_reminders_automatic",
        "care_reminders",
        ["horse_id", "care_type_id"],
        unique=True,
        postgresql_where=sa.text("automatic = true"),
    )


def downgrade() -> None:
    """Refuser un retour qui ferait perdre une règle automatique ou une fréquence annuelle."""
    connection = op.get_bind()
    if connection.scalar(
        sa.text(
            "SELECT count(*) FROM care_reminders WHERE automatic = true OR frequency_unit = 'years'"
        )
    ):
        raise RuntimeError(
            "Convertir ou retirer les rappels automatiques et annuels avant ce retour de migration."
        )
    op.drop_index("uq_care_reminders_automatic", table_name="care_reminders")
    op.drop_constraint("ck_care_reminders_schedule", "care_reminders", type_="check")
    op.drop_constraint("ck_care_reminders_frequency", "care_reminders", type_="check")
    op.create_check_constraint(
        "ck_care_reminders_frequency",
        "care_reminders",
        "(frequency_interval IS NULL AND frequency_unit IS NULL) OR "
        "(frequency_interval IS NOT NULL AND frequency_unit IS NOT NULL "
        "AND frequency_interval BETWEEN 1 AND 999 "
        "AND frequency_unit IN ('days', 'weeks', 'months'))",
    )
    op.alter_column("care_reminders", "due_date", existing_type=sa.Date(), nullable=False)
    op.drop_column("care_reminders", "automatic")
