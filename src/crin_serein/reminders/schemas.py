"""Valider une date choisie ou une règle automatique, sans saisie de responsable.

Les dates passées restent autorisées pour reprendre un suivi déjà en retard.
Une répétition ne fixe aucune cadence médicale ; l'utilisateur choisit la valeur.

Le contrat distingue l'absence de soin de départ d'un dépassement de la plage de dates.
Les sorties transportent aussi la source de la règle, afin que l'interface ouvre le bon
réglage plutôt que de modifier un héritage comme une ligne indépendante.
"""

import re
from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

FrequencyUnit = Literal["days", "weeks", "months", "years"]


class AutomaticReminderInput(BaseModel):
    """Définir une seule durée à appliquer aux chevaux actuels du compte, sans date saisie."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    care_type_id: UUID
    frequency_interval: int = Field(ge=1, le=999, strict=True)
    frequency_unit: FrequencyUnit


class ReminderInput(BaseModel):
    """Exiger une date manuelle ou une fréquence automatique, jamais deux dates concurrentes."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    care_type_id: UUID
    automatic: bool = Field(default=False, strict=True)
    due_date: date | None = Field(default=None, validate_default=True)
    frequency_interval: int | None = Field(default=None, ge=1, le=999, strict=True)
    # Valider aussi la valeur par défaut détecte une fréquence sans unité omise du JSON.
    frequency_unit: FrequencyUnit | None = Field(default=None, validate_default=True)

    @field_validator("due_date", mode="before")
    @classmethod
    def require_calendar_date(cls, value: object, info: ValidationInfo) -> object:
        """Refuser les horodatages et nombres, puis laisser Pydantic vérifier le calendrier."""
        if info.data.get("automatic") is True:
            if value is not None:
                raise ValueError("La date automatique vient du dernier soin, pas d'une saisie")
            return None
        if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
            raise ValueError("Le rappel attend une date au format AAAA-MM-JJ")
        return value

    @field_validator("frequency_unit")
    @classmethod
    def require_complete_frequency(
        cls, value: FrequencyUnit | None, info: ValidationInfo
    ) -> FrequencyUnit | None:
        """Conserver un rappel ponctuel avec deux null, ou exiger une fréquence complète."""
        if info.data.get("automatic") is True and value is None:
            raise ValueError("Un rappel automatique doit préciser sa fréquence")
        if "frequency_interval" in info.data and (
            (info.data["frequency_interval"] is None) != (value is None)
        ):
            raise ValueError("La fréquence doit préciser à la fois un nombre et une unité")
        return value


class ReminderUpdateInput(ReminderInput):
    """Identifier la révision du rappel individuel avant sa modification."""

    revision: UUID


class GeneralReminderUpdateInput(AutomaticReminderInput):
    """Identifier la révision de la règle générale avant sa modification."""

    revision: UUID


class ReminderSchedule(BaseModel):
    """Distinguer la prochaine date, l'attente du premier soin et une limite calendaire."""

    last_care_date: date | None
    due_date: date | None
    calculation_error: Literal["date_out_of_range"] | None = None


class ReminderView(ReminderSchedule):
    """Exposer une date choisie ou calculée depuis le dernier soin du même cheval et type."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    horse_id: UUID
    care_type_id: UUID
    automatic: bool
    frequency_interval: int | None
    frequency_unit: FrequencyUnit | None
    created_at: datetime
    updated_at: datetime
    revision: UUID
    source: Literal["general", "specific", "punctual"]
    general_reminder_id: UUID | None = None


class HorseReminderSchedule(ReminderSchedule):
    """Associer chaque aperçu à son cheval autorisé, y compris avant son premier soin."""

    horse_id: UUID
    horse_name: str
    source: Literal["general", "specific"] = "general"


class GeneralReminderView(AutomaticReminderInput):
    """Restituer le réglage commun indépendamment des exceptions et des chevaux présents."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    created_at: datetime
    updated_at: datetime
    revision: UUID


class GeneralReminderResult(BaseModel):
    """Confirmer la règle enregistrée et les échéances effectives, exceptions comprises."""

    rule: GeneralReminderView
    reminders: list[ReminderView]


class ReminderListView(BaseModel):
    """Borner les rappels effectifs avec le total de la sélection avant pagination."""

    items: list[ReminderView]
    total: int
    offset: int
    limit: int


class ReminderCalendarDay(BaseModel):
    """Fournir un compteur complet et au plus deux aperçus pour une journée."""

    day: date
    total: int
    items: list[ReminderView]


class ReminderCalendarView(BaseModel):
    """Résumer le seul mois demandé et compter séparément les rappels sans date."""

    month: str
    days: list[ReminderCalendarDay]
    undated_total: int
