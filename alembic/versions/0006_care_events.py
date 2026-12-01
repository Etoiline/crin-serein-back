"""Préparer le catalogue des huit soins et leur historique sans réécrire les chevaux.

Les choix et identifiants du catalogue sont figés dans cette révision : aucun
import des modèles actuels ne doit changer son résultat lors d'un déploiement
ultérieur. Les droits des nouvelles tables suivent les privilèges déjà provisionnés.

Les suppressions de chevaux emportent leur historique, tandis qu'un type référencé reste
protégé. Le catalogue est initialisé dans la migration pour qu'une base neuve retrouve
les mêmes codes et identifiants que les contrats applicatifs.
"""

from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from alembic import op

revision: str = "0006_care_events"
down_revision: str | None = "0005_horses"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Créer le catalogue, l'historique vide, leurs contraintes et leurs index."""
    care_types = op.create_table(
        "care_types",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("label", sa.String(100), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code"),
        sa.CheckConstraint("length(trim(code)) BETWEEN 1 AND 32", name="ck_care_types_code_length"),
        sa.CheckConstraint(
            "length(trim(label)) BETWEEN 1 AND 100", name="ck_care_types_label_length"
        ),
    )
    # Les UUID déterministes gardent les huit références identiques d'une base à
    # l'autre et lors d'une remontée de la révision dans les seuls essais isolés.
    op.bulk_insert(
        care_types,
        [
            {
                "id": uuid5(NAMESPACE_URL, f"crin-serein:care-types:{code}"),
                "code": code,
                "label": label,
            }
            for code, label in (
                ("marechal", "Maréchal"),
                ("vaccin", "Vaccin"),
                ("dentiste", "Dentiste"),
                ("osteo", "Ostéo"),
                ("vermifuge", "Vermifuge"),
                ("veterinaire", "Vétérinaire"),
                ("cure", "Cure"),
                ("autre", "Autre"),
            )
        ],
    )
    op.create_table(
        "care_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("horse_id", sa.Uuid(), nullable=False),
        sa.Column("care_type_id", sa.Uuid(), nullable=False),
        sa.Column("care_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("professional", sa.String(100), nullable=True),
        sa.Column("product", sa.String(100), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["horse_id"], ["horses.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["care_type_id"], ["care_types.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("end_date >= care_date", name="ck_care_events_date_order"),
        sa.CheckConstraint(
            "length(trim(professional)) BETWEEN 1 AND 100",
            name="ck_care_events_professional_length",
        ),
        sa.CheckConstraint(
            "length(trim(product)) BETWEEN 1 AND 100", name="ck_care_events_product_length"
        ),
        sa.CheckConstraint("length(notes) BETWEEN 1 AND 5000", name="ck_care_events_notes_length"),
        sa.CheckConstraint("updated_at >= created_at", name="ck_care_events_timestamps"),
    )
    op.create_index("ix_care_events_horse_date", "care_events", ["horse_id", "care_date", "id"])
    op.create_index("ix_care_events_care_type_id", "care_events", ["care_type_id"])


def downgrade() -> None:
    """Retirer les soins et le catalogue dans une base de test isolée uniquement.

    Cette opération détruit l'historique des soins. Les comptes et chevaux sont
    conservés, mais aucun retour de révision n'est lancé sur la base de travail.
    """
    op.drop_table("care_events")
    op.drop_table("care_types")
