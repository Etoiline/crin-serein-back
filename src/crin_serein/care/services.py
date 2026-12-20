"""Contrôler les références d'un soin et l'accès à son cheval dans les requêtes SQL.

La construction de requête est séparée de son exécution paginée pour conserver un total
fidèle aux filtres. Un mois exige une année ; les bornes inclusives restent valides
jusqu'à décembre 9999 sans construire de date hors contrat.
"""

from calendar import monthrange
from collections.abc import Mapping
from datetime import date
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import Select, delete, func, select, update
from sqlalchemy.orm import Session

from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error
from crin_serein.care.models import CareEvent, CareType
from crin_serein.care.schemas import CareListView, CareView
from crin_serein.care.search import care_search_condition
from crin_serein.horses.models import Horse
from crin_serein.horses.services import horse_belongs_to, owned_horse


def care_history_query(
    database: Session,
    owner_id: UUID,
    horse_id: UUID | None = None,
    care_type_id: UUID | None = None,
    search: str = "",
    year: int | None = None,
    month: int | None = None,
) -> Select[CareEvent]:
    """Partager les mêmes droits et filtres avant le comptage et la pagination."""
    statement = (
        select(CareEvent)
        .join(Horse, Horse.id == CareEvent.horse_id)
        .where(Horse.owner_id == owner_id)
    )
    if horse_id is not None:
        owned_horse(database, horse_id, owner_id)
        statement = statement.where(CareEvent.horse_id == horse_id)
    if care_type_id is not None:
        validate_care_type(database, care_type_id)
        statement = statement.where(CareEvent.care_type_id == care_type_id)
    if month is not None and year is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "validation_error",
                "message": "Choisissez une année pour filtrer les soins par mois.",
                "fields": ["year"],
            },
        )
    if year is not None:
        # La date de début reste la référence des cures, comme dans les dépenses.
        # Une borne inclusive évite de construire l'an 10000 pour décembre 9999.
        first = date(year, month or 1, 1)
        last = date(year, month, monthrange(year, month)[1]) if month else date(year, 12, 31)
        statement = statement.where(CareEvent.care_date.between(first, last))
    return statement.where(care_search_condition(search))


def care_history_page(
    database: Session, statement: Select[CareEvent], offset: int, limit: int
) -> CareListView:
    """Limiter les lignes en SQL avec un ordre stable, y compris à dates identiques."""
    total = database.scalar(select(func.count()).select_from(statement.subquery())) or 0
    events = database.scalars(
        statement.order_by(CareEvent.care_date.desc(), CareEvent.created_at.desc(), CareEvent.id)
        .offset(offset)
        .limit(limit)
    )
    return CareListView(
        items=[CareView.model_validate(care) for care in events],
        total=total,
        offset=offset,
        limit=limit,
    )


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


def care_revision_conflict() -> HTTPException:
    """Inviter le responsable à relire le soin avant de confirmer l'opération."""
    return auth_error(
        409,
        "care_revision_conflict",
        "Ce soin a été modifié depuis sa lecture. Rechargez-le avant de continuer.",
    )


def update_owned_care(
    database: Session,
    horse_id: UUID,
    care_id: UUID,
    owner_id: UUID,
    revision: UUID,
    changes: Mapping[str, object],
) -> CareView:
    """Vérifier le responsable et la révision dans l'instruction qui enregistre le soin."""
    owner = horse_belongs_to(horse_id, owner_id)
    saved = database.scalars(
        update(CareEvent)
        .where(CareEvent.id == care_id, CareEvent.horse_id == horse_id, owner)
        .where(CareEvent.revision == revision)
        .values(**changes, revision=uuid4(), updated_at=now_utc())
        .returning(CareEvent)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if saved is None:
        owned_care(database, horse_id, care_id, owner_id)
        raise care_revision_conflict()
    # Répondre avec les valeurs de cette écriture, capturées avant de libérer la ligne.
    result = CareView.model_validate(saved)
    database.commit()
    return result


def delete_owned_care(
    database: Session, horse_id: UUID, care_id: UUID, owner_id: UUID, revision: UUID
) -> None:
    """Retirer le soin présenté, même si plusieurs onglets écrivent simultanément.

    La révision porte sur le soin lui-même. Une correction de prix ou de date
    invalide la confirmation et conserve les données des dépenses et des rappels.
    """
    removed = database.scalar(
        delete(CareEvent)
        .where(CareEvent.id == care_id, CareEvent.horse_id == horse_id)
        .where(horse_belongs_to(horse_id, owner_id), CareEvent.revision == revision)
        .returning(CareEvent.id)
    )
    if removed is None:
        # La lecture distingue le conflit d'un soin absent, étranger ou lié à un autre cheval.
        owned_care(database, horse_id, care_id, owner_id)
        raise care_revision_conflict()
