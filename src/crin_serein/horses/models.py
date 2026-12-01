"""Déclarer les fiches chevaux et leurs contraintes indépendantes du client web.

Le responsable est une identité de compte stable, jamais une adresse email. Deux
colonnes de naissance exclusives préservent la précision réellement connue : une
année seule ne devient pas une date fictive. Les soins référencent leur cheval
avec une cascade SQL afin d'être retirés lors de sa suppression explicite.

La photo et son identifiant de version forment une paire cohérente : l'une ne doit pas
exister sans l'autre. Le stockage privé suit ainsi les sauvegardes et suppressions de la
fiche, et les vues publiques sélectionnent explicitement les informations exposées.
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

    Le nom n'est pas unique ; l'UUID distingue les homonymes. RESTRICT empêche
    une suppression SQL du compte d'effacer implicitement son carnet. Aucun
    transfert de responsabilité ni suppression de compte n'est exposé. La fiche
    du cheval peut être supprimée explicitement par son responsable.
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
    # La liste ne charge jamais les octets ; seule la route privée de photo les lit.
    photo_data: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    photo_version: Mapped[UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    @property
    def photo_url(self) -> str | None:
        """Identifier la dernière photo sans exposer les octets dans les listes JSON."""
        if self.photo_version is None:
            return None
        return f"/horses/{self.id}/photo?v={self.photo_version}"
