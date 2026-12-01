"""Conserver les textes publiés et un historique d'acceptation indépendant des sessions.

Le compteur partagé ordonne les publications et sérialise publication et acceptation.
Une correction mineure ne crée pas de nouvelle obligation pour les anciens inscrits.

Le numéro de publication ordonne les textes, tandis que la révision protège l'édition
d'un brouillon : ces compteurs ne sont pas interchangeables. Les preuves relient un
compte et une version sans dépendre d'une session de navigateur particulière.
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from crin_serein.db.base import Base


class TermsRegistry(Base):
    """Réserver un verrou stable même avant la toute première publication."""

    __tablename__ = "terms_registry"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_terms_registry_singleton"),
        CheckConstraint("publication_count >= 0", name="ck_terms_registry_count"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    publication_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class TermsVersion(Base):
    """Permettre l'édition d'un brouillon puis figer son texte lors de la publication."""

    __tablename__ = "terms_versions"
    __table_args__ = (
        CheckConstraint("length(trim(version)) BETWEEN 1 AND 40", name="ck_terms_version_label"),
        CheckConstraint("length(trim(content)) BETWEEN 1 AND 100000", name="ck_terms_content"),
        CheckConstraint("length(trim(change_summary)) BETWEEN 1 AND 3000", name="ck_terms_summary"),
        CheckConstraint("revision > 0", name="ck_terms_revision"),
        CheckConstraint(
            "(published_at IS NULL AND publication_number IS NULL) OR "
            "(published_at IS NOT NULL AND publication_number IS NOT NULL "
            "AND publication_number > 0)",
            name="ck_terms_publication",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    version: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    change_summary: Mapped[str] = mapped_column(Text, nullable=False)
    requires_acceptance: Mapped[bool] = mapped_column(Boolean, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Une publication prend effet immédiatement ; son numéro ne dépend pas de l'horloge.
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    publication_number: Mapped[int | None] = mapped_column(Integer, unique=True)


class TermsAcceptance(Base):
    """Ajouter une preuve par compte et version, sans écraser les accords précédents."""

    __tablename__ = "terms_acceptances"
    __table_args__ = (
        UniqueConstraint("user_id", "terms_version_id", name="uq_terms_acceptance_user_version"),
        CheckConstraint("channel = 'web'", name="ck_terms_acceptance_channel"),
        CheckConstraint(
            "context IN ('registration', 'account')", name="ck_terms_acceptance_context"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    terms_version_id: Mapped[UUID] = mapped_column(
        ForeignKey("terms_versions.id", ondelete="RESTRICT"), nullable=False
    )
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Le serveur fixe le canal et le contexte ; le client ne peut pas les déclarer.
    channel: Mapped[str] = mapped_column(String(10), nullable=False)
    context: Mapped[str] = mapped_column(String(20), nullable=False)
