"""Conserver les fiches chevaux et leurs photos privées.

La date et l'année de naissance sont exclusives pour conserver la précision saisie.
La photo et son identifiant de version sont enregistrés ou retirés ensemble.
"""

from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from crin_serein.db.base import Base


class Horse(Base):
    """Conserver une fiche appartenant à un seul responsable.

    L'UUID distingue les homonymes. Lors de l'effacement différé d'un compte,
    RESTRICT impose de supprimer ses fiches avant la ligne du compte.
    """

    __tablename__ = "horses"
    __table_args__ = (
        CheckConstraint("length(trim(name)) BETWEEN 1 AND 100", name="ck_horses_name_length"),
        CheckConstraint(
            "birth_date IS NULL OR birth_year IS NULL", name="ck_horses_birth_precision"
        ),
        CheckConstraint("birth_year BETWEEN 1 AND 9999", name="ck_horses_birth_year"),
        CheckConstraint("sex IN ('mare', 'gelding', 'stallion')", name="ck_horses_sex"),
        CheckConstraint("length(trim(breed)) BETWEEN 1 AND 100", name="ck_horses_breed_length"),
        CheckConstraint("length(notes) <= 5000", name="ck_horses_notes_length"),
        CheckConstraint(
            "(photo_data IS NULL) = (photo_version IS NULL)", name="ck_horses_photo_pair"
        ),
        CheckConstraint("updated_at >= created_at", name="ck_horses_timestamps"),
        Index("ix_horses_owner_id", "owner_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    birth_date: Mapped[date | None] = mapped_column(Date)
    birth_year: Mapped[int | None] = mapped_column(Integer)
    # Le code « stallion » contient huit caractères, contrairement à « gelding ».
    sex: Mapped[str | None] = mapped_column(String(8))
    breed: Mapped[str | None] = mapped_column(String(100))
    notes: Mapped[str | None] = mapped_column(Text)
    # Le chargement différé allège les lectures de fiches. La route photo et l'export
    # chargent les octets quand ils en ont besoin.
    photo_data: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    photo_version: Mapped[UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Une sauvegarde de la fiche ou un ajout soumis à sa cascade renouvelle ce jeton.
    # Un soin ou rappel ajouté après la confirmation doit empêcher l'ancien DELETE.
    revision: Mapped[UUID] = mapped_column(Uuid, nullable=False, default=uuid4)

    @property
    def photo_url(self) -> str | None:
        """Identifier la dernière photo sans exposer les octets dans les listes JSON."""
        if self.photo_version is None:
            return None
        return f"/horses/{self.id}/photo?v={self.photo_version}"
