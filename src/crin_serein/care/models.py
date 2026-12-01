"""Déclarer le catalogue commun et les soins réalisés par cheval.

La date du soin devient le début pour une cure ; sa fin reste facultative.
Les références SQL suppriment les soins avec leur cheval, tout en conservant
le catalogue. Les règles liées au jour courant et au type Cure seront contrôlées
par les contrats d'entrée de l'API, indépendamment des contraintes SQL.

Les montants utilisent une colonne décimale, indépendante des arrondis binaires du
navigateur. Les index servent les lectures par cheval, type et date ; les contrats
publics restent définis dans schemas.py plutôt que déduits de toutes les colonnes.
"""

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from crin_serein.db.base import Base


class CareType(Base):
    """Identifier un type prédéfini par un UUID et un code unique stable.

    La migration initialise le catalogue. L'historique utilise son identifiant :
    la suppression d'un type encore référencé est refusée par PostgreSQL.
    """

    __tablename__ = "care_types"
    __table_args__ = (
        CheckConstraint("length(trim(code)) BETWEEN 1 AND 32", name="ck_care_types_code_length"),
        CheckConstraint("length(trim(label)) BETWEEN 1 AND 100", name="ck_care_types_label_length"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    label: Mapped[str] = mapped_column(String(100), nullable=False)


class CareEvent(Base):
    """Conserver une intervention sans imposer d'unicité par type et par jour.

    Aucun owner_id n'est recopié : le responsable vient toujours du cheval.
    CASCADE s'applique seulement à la référence au cheval ; supprimer un soin
    ne supprime ni son cheval ni le type commun. Sans collection ORM sur Horse,
    la base réalise cette cascade, y compris pour un DELETE SQL direct.
    """

    __tablename__ = "care_events"
    __table_args__ = (
        CheckConstraint("end_date >= care_date", name="ck_care_events_date_order"),
        CheckConstraint(
            "length(trim(professional)) BETWEEN 1 AND 100",
            name="ck_care_events_professional_length",
        ),
        CheckConstraint(
            "length(trim(product)) BETWEEN 1 AND 100", name="ck_care_events_product_length"
        ),
        CheckConstraint("length(notes) BETWEEN 1 AND 5000", name="ck_care_events_notes_length"),
        # La borne supérieure exclut aussi NaN, que PostgreSQL classe au-dessus
        # des nombres finis. Le montant absent reste distinct d'un soin gratuit.
        CheckConstraint("price BETWEEN 0 AND 99999999.99", name="ck_care_events_price_range"),
        CheckConstraint("updated_at >= created_at", name="ck_care_events_timestamps"),
        Index("ix_care_events_horse_date", "horse_id", "care_date", "id"),
        Index("ix_care_events_care_type_id", "care_type_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    horse_id: Mapped[UUID] = mapped_column(
        ForeignKey("horses.id", ondelete="CASCADE"), nullable=False
    )
    care_type_id: Mapped[UUID] = mapped_column(
        ForeignKey("care_types.id", ondelete="RESTRICT"), nullable=False
    )
    care_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date)
    professional: Mapped[str | None] = mapped_column(String(100))
    product: Mapped[str | None] = mapped_column(String(100))
    notes: Mapped[str | None] = mapped_column(Text)
    # NUMERIC et Decimal conservent les centimes sans approximation binaire.
    price: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
