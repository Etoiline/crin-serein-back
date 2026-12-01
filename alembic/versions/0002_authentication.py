"""Ajouter le schéma d'authentification après le socle initial du backend.

Les quatre tables sont créées sans modifier les données déjà présentes. Cette
révision décrit explicitement colonnes, contraintes et index : elle ne doit pas
dépendre de modèles Python qui évolueront après son écriture. Le service migrations
dispose des droits de structure ; l'API conserve seulement ses droits applicatifs.

Le schéma garde séparément les comptes, les sessions, les preuves temporaires et les
compteurs de tentatives. Les références et index sont créés ici pour rendre les
contrôles persistants, même quand plusieurs processus utilisent l'API.
"""

import sqlalchemy as sa
from alembic import op

# Alembic utilise ces identifiants pour ordonner les révisions et enregistrer la
# progression. Ils restent stables après application à une base persistante.
revision: str = "0002_authentication"
down_revision: str | None = "0001_initialize_backend"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Créer les tables dans public dans l'ordre de leurs dépendances.

    users précède les sessions et liens qui le référencent. Les droits par défaut
    configurés pour le rôle de migration donnent le CRUD au rôle API sans lui
    accorder de DDL. Les contraintes protègent aussi les écritures concurrentes
    ou directes, au-delà de la validation des formulaires.
    """
    # L'unicité de l'email est garantie par SQL. Les dates avec fuseau représentent
    # des instants UTC ; une vérification absente reste explicitement nullable.
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("display_name", sa.String(80), nullable=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
        sa.CheckConstraint("email = lower(email)", name="ck_users_email_normalized"),
        sa.CheckConstraint("length(email) <= 254", name="ck_users_email_length"),
    )
    # La session distingue les limites d'inactivité et absolue. La cascade supprime
    # ses références si le compte est supprimé ; token_hash demeure unique.
    op.create_table(
        "auth_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        # Une session anonyme ne peut accéder à aucune donnée privée ; elle protège seulement CSRF.
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("csrf_token", sa.String(43), nullable=False),
        sa.Column("remember_me", sa.Boolean(), nullable=False),
        sa.Column("idle_seconds", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.CheckConstraint("idle_seconds > 0", name="ck_auth_sessions_idle_positive"),
        sa.CheckConstraint("expires_at > created_at", name="ck_auth_sessions_expiration"),
    )
    for name in ("user_id", "expires_at"):
        op.create_index(f"ix_auth_sessions_{name}", "auth_sessions", [name])
    # purpose sépare les deux usages de lien et used_at permet sa consommation
    # atomique. Les index servent aux révocations par compte et aux purges d'expiration.
    op.create_table(
        "account_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("purpose", sa.String(20), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "purpose IN ('verify_email', 'reset_password')", name="ck_account_tokens_purpose"
        ),
        sa.CheckConstraint("expires_at > created_at", name="ck_account_tokens_expiration"),
    )
    for name in ("user_id", "expires_at"):
        op.create_index(f"ix_account_tokens_{name}", "account_tokens", [name])
    # La clé d'un compteur est l'empreinte de sa portée et de son critère. Sa clé
    # primaire est le point de sérialisation des incréments entre workers API.
    op.create_table(
        "auth_rate_limits",
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("key"),
        sa.CheckConstraint("attempts > 0", name="ck_auth_rate_limits_attempts"),
    )
    op.create_index("ix_auth_rate_limits_expires_at", "auth_rate_limits", ["expires_at"])


def downgrade() -> None:
    """Retirer les tables dans l'ordre inverse des dépendances.

    Ce retour supprime les comptes et leurs accès : il sert aux piles d'essai
    isolées ou à une restauration préparée, jamais à un simple redémarrage local.
    Les tests de migration n'exécutent pas ce downgrade sur le volume de travail.
    """
    op.drop_table("auth_rate_limits")
    op.drop_table("account_tokens")
    op.drop_table("auth_sessions")
    op.drop_table("users")
