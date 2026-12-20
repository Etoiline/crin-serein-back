"""Conserver les dates choisies et les règles calculées après le dernier soin réalisé.

Le responsable reste celui du cheval. La base supprime ses rappels avec sa fiche
et protège le catalogue commun ; une fréquence doit toujours préciser son unité.

Une règle automatique conserve une fréquence et laisse sa date dérivée à la lecture. Les
contraintes d'unicité empêchent les règles spécifiques concurrentes d'un même couple
cheval/type, et les réglages généraux appartiennent directement au responsable.
"""

from datetime import date, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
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


class CareReminder(Base):
    """Garder une seule règle automatique par cheval et type, sans dupliquer les soins."""

    __tablename__ = "care_reminders"
    __table_args__ = (
        CheckConstraint(
            "(frequency_interval IS NULL AND frequency_unit IS NULL) OR "
            "(frequency_interval IS NOT NULL AND frequency_unit IS NOT NULL "
            "AND frequency_interval BETWEEN 1 AND 999 "
            "AND frequency_unit IN ('days', 'weeks', 'months', 'years'))",
            name="ck_care_reminders_frequency",
        ),
        CheckConstraint(
            "(automatic = false AND due_date IS NOT NULL) OR "
            "(automatic = true AND due_date IS NULL AND frequency_interval IS NOT NULL "
            "AND frequency_unit IS NOT NULL)",
            name="ck_care_reminders_schedule",
        ),
        CheckConstraint("updated_at >= created_at", name="ck_care_reminders_timestamps"),
        Index("ix_care_reminders_horse_due", "horse_id", "due_date", "id"),
        Index("ix_care_reminders_care_type_id", "care_type_id"),
        Index(
            "uq_care_reminders_automatic",
            "horse_id",
            "care_type_id",
            unique=True,
            postgresql_where=text("automatic = true"),
            sqlite_where=text("automatic = true"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    horse_id: Mapped[UUID] = mapped_column(
        ForeignKey("horses.id", ondelete="CASCADE"), nullable=False
    )
    care_type_id: Mapped[UUID] = mapped_column(
        ForeignKey("care_types.id", ondelete="RESTRICT"), nullable=False
    )
    automatic: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # La date automatique est dérivée à la lecture pour suivre aussi une correction
    # ou une suppression de soin, sans synchronisation ni tâche planifiée fragile.
    due_date: Mapped[date | None] = mapped_column(Date)
    frequency_interval: Mapped[int | None] = mapped_column(Integer)
    frequency_unit: Mapped[str | None] = mapped_column(String(6))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revision: Mapped[UUID] = mapped_column(Uuid, nullable=False, default=uuid4)


class GeneralCareReminder(Base):
    """Définir une fréquence commune, héritée uniquement en l'absence de règle spécifique."""

    __tablename__ = "general_care_reminders"
    __table_args__ = (
        CheckConstraint(
            "frequency_interval BETWEEN 1 AND 999 AND "
            "frequency_unit IN ('days', 'weeks', 'months', 'years')",
            name="ck_general_care_reminders_frequency",
        ),
        CheckConstraint("updated_at >= created_at", name="ck_general_care_reminders_timestamps"),
        Index("uq_general_care_reminders_owner_type", "owner_id", "care_type_id", unique=True),
        Index("ix_general_care_reminders_care_type_id", "care_type_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    care_type_id: Mapped[UUID] = mapped_column(
        ForeignKey("care_types.id", ondelete="RESTRICT"), nullable=False
    )
    frequency_interval: Mapped[int] = mapped_column(Integer, nullable=False)
    frequency_unit: Mapped[str] = mapped_column(String(6), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Les échéances héritées partagent la révision de leur règle générale.
    revision: Mapped[UUID] = mapped_column(Uuid, nullable=False, default=uuid4)
