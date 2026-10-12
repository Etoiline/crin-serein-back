"""Contrôler les références d'un soin et l'accès à son cheval dans les requêtes SQL."""

from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from crin_serein.auth.services import auth_error
from crin_serein.care.models import CareEvent, CareType
from crin_serein.horses.models import Horse


def invalid_care_field(field: Literal["care_type_id", "end_date"]) -> HTTPException:
    """Nommer le champ à corriger sans recopier sa valeur ni les détails du catalogue."""
    return HTTPException(
        status_code=422,
        detail={
            "code": "validation_error",
            "message": "Vérifiez les informations saisies dans le formulaire.",
            "fields": [field],
        },
    )


def validate_care_type(
    database: Session, care_type_id: UUID, end_date: date | None = None
) -> CareType:
    """Exiger un type connu et réserver la fin facultative au code stable cure."""
    care_type = database.get(CareType, care_type_id)
    if care_type is None:
        raise invalid_care_field("care_type_id")
    if end_date is not None and care_type.code != "cure":
        raise invalid_care_field("end_date")
    return care_type


def owned_care(database: Session, horse_id: UUID, care_id: UUID, owner_id: UUID) -> CareEvent:
    """Vérifier ensemble le soin, son cheval et le responsable avant de le charger.

    Un soin absent, associé à un autre cheval ou appartenant à autrui produit
    le même refus. La jointure ne charge jamais un soin étranger en mémoire.
    """
    care = database.scalar(
        select(CareEvent)
        .join(Horse, Horse.id == CareEvent.horse_id)
        .where(CareEvent.id == care_id, Horse.id == horse_id, Horse.owner_id == owner_id)
    )
    if care is None:
        raise auth_error(
            404,
            "care_not_found",
            "Ce soin est introuvable ou vous n'avez pas accès à son historique.",
        )
    return care
