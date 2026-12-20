"""Valider les soins saisis et sélectionner les données publiques de leur historique.

POST et PUT utilisent une saisie complète, sans responsabilité ni identifiant
libre. Les dates restent calendaires ; le jour courant suit la convention UTC
déjà utilisée pour les chevaux. Le type Cure est vérifié depuis le catalogue SQL.

Un prix absent, un montant nul et un prix positif représentent des saisies différentes.
Les contraintes de longueur et de calendrier bornent l'entrée ; le service contrôle
ensuite que le type référencé existe et autorise les champs propres à une cure.
"""

import re
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_serializer, field_validator

from crin_serein.auth.security import now_utc


class CareInput(BaseModel):
    """Accepter les sept champs retenus et effacer les informations facultatives omises."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    care_type_id: UUID
    care_date: date
    # Déclarer la fin après le début permet à son validateur de lire une date
    # déjà validée et de rattacher une incohérence au seul champ end_date.
    end_date: date | None = None
    professional: str | None = Field(default=None, max_length=100)
    product: str | None = Field(default=None, max_length=100)
    notes: str | None = Field(default=None, max_length=5000)
    price: Decimal | None = Field(
        default=None,
        ge=Decimal("0"),
        le=Decimal("99999999.99"),
        max_digits=10,
        decimal_places=2,
        allow_inf_nan=False,
        description="Prix facultatif en euros, au centime près ; 0 indique un soin gratuit.",
    )

    @field_validator("price", mode="before")
    @classmethod
    def clean_optional_price(cls, value: object) -> object:
        """Traiter le prix vide comme absent sans convertir les nombres en flottants."""
        return value.strip() or None if isinstance(value, str) else value

    @field_validator("professional", "product", "notes", mode="before")
    @classmethod
    def clean_optional_text(cls, value: object) -> object:
        """Retirer les espaces périphériques, garder les paragraphes et normaliser le vide."""
        if isinstance(value, str):
            return value.replace("\r\n", "\n").strip() or None
        return value

    @field_validator("professional", "product")
    @classmethod
    def validate_label(cls, value: str | None) -> str | None:
        """Refuser les caractères de contrôle dans les noms et produits."""
        if value is not None and any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Le libellé contient un caractère de contrôle")
        return value

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, value: str | None) -> str | None:
        """Autoriser paragraphes et tabulations sans accepter les autres contrôles."""
        if value is not None and any(
            (ord(char) < 32 and char not in "\n\t") or ord(char) == 127 for char in value
        ):
            raise ValueError("Les notes contiennent un caractère de contrôle")
        return value

    @field_validator("care_date", "end_date", mode="before")
    @classmethod
    def require_calendar_date(cls, value: object, info: ValidationInfo) -> object:
        """Refuser les horodatages et conversions numériques ; seule une fin peut être vide."""
        if info.field_name == "end_date" and (
            value is None or isinstance(value, str) and not value.strip()
        ):
            return None
        if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
            raise ValueError("Le soin attend une date au format AAAA-MM-JJ")
        return value

    @field_validator("care_date")
    @classmethod
    def validate_care_date(cls, value: date) -> date:
        """Autoriser les soins anciens ou du jour courant, sans créer d'échéance future."""
        if value > now_utc().date():
            raise ValueError("La date du soin ne peut pas être future")
        return value

    @field_validator("end_date")
    @classmethod
    def validate_end_date(cls, value: date | None, info: ValidationInfo) -> date | None:
        """Autoriser une fin prévue, mais jamais antérieure à un début valide."""
        start = info.data.get("care_date")
        if value is not None and isinstance(start, date) and value < start:
            raise ValueError("La fin de cure ne peut pas précéder son début")
        return value


class CareUpdateInput(CareInput):
    """Associer les champs modifiés à la révision lue par le formulaire."""

    revision: UUID


class CareTypeView(BaseModel):
    """Retourner l'identifiant, le code stable et le libellé d'un type prédéfini."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    code: str
    label: str


class CareView(BaseModel):
    """Exposer un soin confirmé sans propriétaire ni objets internes de session."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    horse_id: UUID
    care_type_id: UUID
    care_date: date
    end_date: date | None
    professional: str | None
    product: str | None
    notes: str | None
    price: Decimal | None = Field(description="Prix en euros, renvoyé avec deux décimales ou null.")
    created_at: datetime
    updated_at: datetime
    revision: UUID

    @field_serializer("price", when_used="json")
    def serialize_price(self, value: Decimal | None) -> str | None:
        """Garder les centimes exacts et un format stable dans les réponses JSON."""
        return format(value, ".2f") if value is not None else None


class CareListView(BaseModel):
    """Borner l'historique et compter tous les soins correspondant aux filtres."""

    items: list[CareView]
    total: int
    offset: int
    limit: int


class CareExpenseMonth(BaseModel):
    """Transmettre une somme mensuelle exacte et distinguer les soins sans prix."""

    month: int
    total: Decimal
    care_count: int
    priced_count: int

    @field_serializer("total", when_used="json")
    def serialize_total(self, value: Decimal) -> str:
        """Ne pas limiter une somme au plafond d'un soin ni passer par un flottant."""
        return format(value, ".2f")


class CareExpensesView(BaseModel):
    """Fournir les douze mois d'une année sans charger un historique paginé."""

    year: int
    years: list[int]
    months: list[CareExpenseMonth]
