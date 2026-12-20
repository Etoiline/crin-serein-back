"""Décrire les tables de compte, de session, de preuve et de quota.

Les contraintes SQL garantissent la cohérence des états persistants. Les services
gèrent leurs transitions sous verrou lorsque plusieurs requêtes peuvent se croiser.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from crin_serein.db.base import Base


class User(Base):
    """Conserver une identité stable et l'état permettant d'autoriser la connexion.

    L'UUID relie le carnet au compte même si son email change. is_active pilote
    la suspension des accès, y compris pendant le délai d'effacement.
    """

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("email = lower(email)", name="ck_users_email_normalized"),
        CheckConstraint("length(email) <= 254", name="ck_users_email_length"),
        CheckConstraint("role IN ('admin', 'user')", name="ck_users_role"),
        # L'inscription précède le choix du mot de passe. Un compte vérifié doit
        # cependant toujours avoir une empreinte, même après une écriture SQL directe.
        CheckConstraint(
            "email_verified_at IS NULL OR password_hash IS NOT NULL",
            name="ck_users_verified_password",
        ),
        CheckConstraint(
            "(deletion_requested_at IS NULL AND deletion_scheduled_at IS NULL "
            "AND deletion_notice_sent_at IS NULL AND deletion_reminder_sent_at IS NULL "
            "AND deletion_retry_at IS NULL) OR "
            "(deletion_requested_at IS NOT NULL AND deletion_scheduled_at IS NOT NULL "
            "AND deletion_scheduled_at > deletion_requested_at AND is_active = false)",
            name="ck_users_deletion_state",
        ),
        Index("ix_users_deletion_scheduled_at", "deletion_scheduled_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(80))
    # Le défaut SQL attribue aussi le rôle ordinaire aux insertions hors ORM.
    role: Mapped[str] = mapped_column(
        String(5), nullable=False, default="user", server_default="user"
    )
    # La confirmation renseigne ensemble l'empreinte Argon2 et la date de vérification.
    # Le compte en attente conserve une empreinte nulle.
    password_hash: Mapped[str | None] = mapped_column(String(255))
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # La suppression différée ferme l'accès immédiatement. Les accusés de remise
    # restent en base pour reprendre les notifications après un redémarrage.
    deletion_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deletion_scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deletion_notice_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deletion_reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deletion_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AccountErasure(Base):
    """Garder une référence minimale pour réappliquer les effacements après restauration.

    Le registre retient un UUID pseudonymisé indépendamment du compte effacé.
    Avant une restauration, l'exploitation exporte une copie pour rejouer l'effacement.
    """

    __tablename__ = "account_erasures"
    user_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    erased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class AuthSession(Base):
    """Conserver la validité du cookie, indépendamment de sa durée côté navigateur.

    user_id=None représente le contexte anonyme nécessaire à CSRF avant connexion.
    Une session authentifiée référence un compte vérifié. Les limites absolue et
    d'inactivité, ainsi que revoked_at, sont contrôlées à chaque lecture privée.
    Une suppression du compte supprime également ses sessions par cascade SQL.
    """

    __tablename__ = "auth_sessions"
    __table_args__ = (
        CheckConstraint("idle_seconds > 0", name="ck_auth_sessions_idle_positive"),
        CheckConstraint("expires_at > created_at", name="ck_auth_sessions_expiration"),
        Index("ix_auth_sessions_user_id", "user_id"),
        Index("ix_auth_sessions_expires_at", "expires_at"),
        # Le lot de révocations se parcourt dans l'ordre des dates et des identifiants.
        Index(
            "ix_auth_sessions_revoked_at",
            "revoked_at",
            "id",
            postgresql_where=text("revoked_at IS NOT NULL"),
            sqlite_where=text("revoked_at IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # La base rapproche le cookie de son empreinte. Le jeton CSRF reste lisible pour
    # être fourni au navigateur et vérifié avec la session correspondante.
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    csrf_token: Mapped[str] = mapped_column(String(43), nullable=False)
    remember_me: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # last_seen_at fait glisser l'échéance d'inactivité. expires_at fixe la borne absolue.
    idle_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AccountToken(Base):
    """Associer chaque lien email à un compte, un usage et une échéance.

    purpose empêche d'utiliser un lien de vérification comme lien de récupération.
    used_at marque sa consommation ou son invalidation ; services.py effectue une
    mise à jour conditionnelle pour qu'un seul appel concurrent puisse réussir.
    La valeur utilisable du lien n'est jamais stockée : seule son empreinte l'est.
    """

    __tablename__ = "account_tokens"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('verify_email', 'reset_password')", name="ck_account_tokens_purpose"
        ),
        CheckConstraint("expires_at > created_at", name="ck_account_tokens_expiration"),
        Index("ix_account_tokens_user_id", "user_id"),
        Index("ix_account_tokens_expires_at", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    purpose: Mapped[str] = mapped_column(String(20), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuthRateLimit(Base):
    """Partager les limites de tentatives entre processus et redémarrages de l'API.

    key est l'empreinte d'une portée et d'une valeur, par exemple connexion + IP.
    attempts compte les demandes dans une fenêtre fixe terminant à expires_at.
    L'incrément atomique en base évite que plusieurs workers acceptent chacun la
    totalité du quota. Hacher une IP ou un email ne garantit pas son anonymisation.
    """

    __tablename__ = "auth_rate_limits"
    __table_args__ = (
        CheckConstraint("attempts > 0", name="ck_auth_rate_limits_attempts"),
        Index("ix_auth_rate_limits_expires_at", "expires_at"),
    )

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class EmailChangeRequest(Base):
    """Conserver un changement d'adresse en attente des preuves des deux boîtes.

    L'adresse du compte reste inchangée pendant cette attente. Deux secrets
    indépendants prouvent l'accès à l'ancienne et à la nouvelle boîte ; seules
    leurs empreintes sont enregistrées. Le UUID du compte reste la référence,
    et old_email empêche d'appliquer une demande devenue obsolète. Une demande
    terminée ou annulée ne peut pas être reprise, même avec ses anciens liens.
    """

    __tablename__ = "email_change_requests"
    __table_args__ = (
        CheckConstraint("old_email = lower(old_email)", name="ck_email_change_old_normalized"),
        CheckConstraint("new_email = lower(new_email)", name="ck_email_change_new_normalized"),
        CheckConstraint("old_email <> new_email", name="ck_email_change_distinct_addresses"),
        CheckConstraint("old_token_hash <> new_token_hash", name="ck_email_change_distinct_tokens"),
        CheckConstraint("expires_at > created_at", name="ck_email_change_expiration"),
        Index("ix_email_change_requests_user_id", "user_id"),
        Index("ix_email_change_requests_expires_at", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    old_email: Mapped[str] = mapped_column(String(254), nullable=False)
    new_email: Mapped[str] = mapped_column(String(254), nullable=False)
    old_token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    new_token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Chaque date est une consommation indépendante. Le verrou de compte coordonne
    # les deux confirmations pour ne changer l'adresse qu'une fois les deux obtenues.
    old_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    new_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
