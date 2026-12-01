"""Ajouter les CGU et leurs preuves sans inventer d'accord pour les comptes existants.

Le registre singleton démarre à zéro, les textes restent à publier et aucune preuve
d'acceptation n'est fabriquée. Les références protègent les versions utilisées par un
accord ; le downgrade refuse la présence de versions pour préserver cet historique.
"""

import sqlalchemy as sa
from alembic import op

revision = "0012_terms_versions"
down_revision = "0011_user_roles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Créer le catalogue vide ; l'administrateur fournit et publie le premier texte."""
    op.create_table(
        "terms_registry",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("publication_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_terms_registry_singleton"),
        sa.CheckConstraint("publication_count >= 0", name="ck_terms_registry_count"),
    )
    op.execute(sa.text("INSERT INTO terms_registry (id, publication_count) VALUES (1, 0)"))
    op.create_table(
        "terms_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.String(40), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("change_summary", sa.Text(), nullable=False),
        sa.Column("requires_acceptance", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("publication_number", sa.Integer()),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("version"),
        sa.UniqueConstraint("publication_number"),
        sa.CheckConstraint("length(trim(version)) BETWEEN 1 AND 40", name="ck_terms_version_label"),
        sa.CheckConstraint("length(trim(content)) BETWEEN 1 AND 100000", name="ck_terms_content"),
        sa.CheckConstraint(
            "length(trim(change_summary)) BETWEEN 1 AND 3000", name="ck_terms_summary"
        ),
        sa.CheckConstraint("revision > 0", name="ck_terms_revision"),
        sa.CheckConstraint(
            "(published_at IS NULL AND publication_number IS NULL) OR "
            "(published_at IS NOT NULL AND publication_number IS NOT NULL "
            "AND publication_number > 0)",
            name="ck_terms_publication",
        ),
    )
    op.create_table(
        "terms_acceptances",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("terms_version_id", sa.Uuid(), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("channel", sa.String(10), nullable=False),
        sa.Column("context", sa.String(20), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["terms_version_id"], ["terms_versions.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("user_id", "terms_version_id", name="uq_terms_acceptance_user_version"),
        sa.CheckConstraint("channel = 'web'", name="ck_terms_acceptance_channel"),
        sa.CheckConstraint(
            "context IN ('registration', 'account')", name="ck_terms_acceptance_context"
        ),
    )
    op.create_index("ix_terms_acceptances_user_id", "terms_acceptances", ["user_id"])


def downgrade() -> None:
    """Refuser de perdre les textes publiés ou les preuves lors d'un retour de schéma."""
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM terms_versions")):
        raise RuntimeError("Les versions de CGU existantes empêchent ce retour de migration.")
    op.drop_table("terms_acceptances")
    op.drop_table("terms_versions")
    op.drop_table("terms_registry")
