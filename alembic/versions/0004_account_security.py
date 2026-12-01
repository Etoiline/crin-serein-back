"""Ajouter les demandes de changement d'email sans modifier les comptes existants.

Les mots de passe et adresses actuels restent en place. La nouvelle table garde
une demande temporaire et deux empreintes de liens distincts, afin de confirmer
les deux boîtes avant toute modification de l'identifiant de connexion.

Une demande conserve l'avancement des confirmations sans remplacer immédiatement
l'adresse courante du compte. Les deux empreintes correspondent à des preuves
indépendantes ; leurs secrets utilisables restent exclusivement dans les liens envoyés.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0004_account_security"
down_revision: str | None = "0003_deferred_password"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Créer les demandes et leurs contraintes avec les droits du rôle migrations.

    Les contraintes protègent la normalisation, la différence des adresses et
    l'indépendance des deux preuves. Les index accélèrent la lecture par compte
    et la purge des demandes expirées ; la cascade évite les références orphelines.
    """
    op.create_table(
        "email_change_requests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("old_email", sa.String(254), nullable=False),
        sa.Column("new_email", sa.String(254), nullable=False),
        sa.Column("old_token_hash", sa.String(64), nullable=False),
        sa.Column("new_token_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("old_confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("new_confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("old_token_hash"),
        sa.UniqueConstraint("new_token_hash"),
        sa.CheckConstraint("old_email = lower(old_email)", name="ck_email_change_old_normalized"),
        sa.CheckConstraint("new_email = lower(new_email)", name="ck_email_change_new_normalized"),
        sa.CheckConstraint("old_email <> new_email", name="ck_email_change_distinct_addresses"),
        sa.CheckConstraint(
            "old_token_hash <> new_token_hash", name="ck_email_change_distinct_tokens"
        ),
        sa.CheckConstraint("expires_at > created_at", name="ck_email_change_expiration"),
    )
    for column in ("user_id", "expires_at"):
        op.create_index(f"ix_email_change_requests_{column}", "email_change_requests", [column])


def downgrade() -> None:
    """Retirer les demandes temporaires en conservant les comptes et leurs adresses.

    Les essais de retour restent réservés à la pile CI isolée. Les demandes en
    attente seraient perdues lors de ce retour, mais aucun compte n'est supprimé.
    """
    op.drop_table("email_change_requests")
