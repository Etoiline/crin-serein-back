"""Valider une fiche complète et sélectionner les informations retournées au web.

L'ajout et le remplacement partagent les mêmes champs métier. Le PUT exige aussi
la révision de la fiche à partir de laquelle la saisie a été préparée. Le responsable
est déduit de la session côté serveur.

La distinction entre une photo omise et une photo explicitement retirée préserve les
images lors d'une simple correction de texte. La précision de naissance reste exclusive
: le contrat ne doit pas produire simultanément une année seule et une date exacte.
"""

import re
from datetime import date, datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from crin_serein.auth.security import now_utc
from crin_serein.horses.photos import MAX_PHOTO_ENCODED

HorseSex = Literal["mare", "gelding", "stallion"]


class HorseInput(BaseModel):
    """Accepter la fiche et une photo facultative sans responsabilité libre.

    La photo omise est conservée en modification ; null la retire. Son contenu
    base64 est borné ici ; le décodage et le réencodage ont lieu dans le thread
    de la route, après les contrôles d'accès et avant l'écriture de la fiche.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str = Field(min_length=1, max_length=100)
    birth_date: date | None = None
    birth_year: int | None = Field(default=None, strict=True, ge=1, le=9999)
    sex: HorseSex | None = None
    breed: str | None = Field(default=None, max_length=100)
    notes: str | None = Field(default=None, max_length=5000)
    photo: str | None = Field(default=None, max_length=MAX_PHOTO_ENCODED + 32)

    @field_validator("name", "breed", "notes", mode="before")
    @classmethod
    def clean_text(cls, value: object) -> object:
        """Retirer les espaces périphériques sans tronquer un texte trop long.

        Les notes conservent leurs paragraphes ; une chaîne facultative vide
        devient None. Le nom vide reste une chaîne afin que min_length le refuse.
        Les labels rejettent leurs contrôles lors de la validation suivante.
        """
        return value.replace("\r\n", "\n").strip() if isinstance(value, str) else value

    @field_validator("name", "breed")
    @classmethod
    def validate_label(cls, value: str | None) -> str | None:
        """Refuser les contrôles invisibles dans les libellés de la fiche."""
        if value is not None and any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError("Le libellé contient un caractère de contrôle")
        return value

    @field_validator("breed", "notes")
    @classmethod
    def empty_optional_text(cls, value: str | None) -> str | None:
        """Représenter une information non renseignée par null dans le contrat."""
        return value or None

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, value: str | None) -> str | None:
        """Autoriser paragraphes et tabulations, mais refuser les autres contrôles."""
        if value is not None and any(
            (ord(char) < 32 and char not in "\n\t") or ord(char) == 127 for char in value
        ):
            raise ValueError("Les notes contiennent un caractère de contrôle")
        return value

    @field_validator("birth_date", mode="before")
    @classmethod
    def require_calendar_date(cls, value: object) -> object:
        """Refuser les horodatages et conversions numériques en date de naissance."""
        if value is not None and (
            not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None
        ):
            raise ValueError("La naissance attend une date au format AAAA-MM-JJ")
        return value

    @field_validator("birth_date")
    @classmethod
    def validate_birth_date(cls, value: date | None) -> date | None:
        """Refuser une naissance future selon la date UTC du service."""
        if value is not None and value > now_utc().date():
            raise ValueError("La naissance ne peut pas être future")
        return value

    @field_validator("birth_year")
    @classmethod
    def validate_birth_year(cls, value: int | None) -> int | None:
        """Refuser une année future, sans inventer de jour ni de mois."""
        if value is not None and value > now_utc().year:
            raise ValueError("La naissance ne peut pas être future")
        return value

    @model_validator(mode="after")
    def validate_birth_precision(self) -> Self:
        """Imposer une seule précision de naissance, ou aucune information."""
        if self.birth_date is not None and self.birth_year is not None:
            raise ValueError("Renseignez une date exacte ou une année seule")
        return self


class HorseUpdateInput(HorseInput):
    """Vérifier la révision lue par le client avant de remplacer la fiche."""

    revision: UUID


class HorseView(BaseModel):
    """Retourner une fiche confirmée, sans exposer owner_id ni les objets du compte."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    birth_date: date | None
    birth_year: int | None
    sex: HorseSex | None
    breed: str | None
    notes: str | None
    photo_url: str | None
    created_at: datetime
    updated_at: datetime
    revision: UUID


class HorseListView(BaseModel):
    """Distinguer le total filtré du carnet complet et borner les fiches chargées."""

    items: list[HorseView]
    total: int
    all_total: int
    offset: int
    limit: int


class HorseOptionView(BaseModel):
    """Fournir les noms de tout le carnet aux sélecteurs sans exposer les notes."""

    id: UUID
    name: str
