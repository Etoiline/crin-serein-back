"""Déclarer les fiches chevaux et leurs contraintes indépendantes du client web.

Le responsable est une identité de compte stable, jamais une adresse email. Deux
colonnes de naissance exclusives préservent la précision réellement connue : une
année seule ne devient pas une date fictive. Les soins référencent leur cheval
avec une cascade SQL afin d'être retirés lors de sa suppression explicite.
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
    sex: Mapped[str | None] = mapped_column(String(7))
    breed: Mapped[str | None] = mapped_column(String(100))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
