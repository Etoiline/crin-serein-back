"""Exposer le catalogue, la vue regroupée et le parcours des soins par cheval.

Les lectures privées et les mutations réutilisent les sessions existantes.
Les droits sont vérifiés en SQL, les écritures exigent le CSRF et la réussite
HTTP attend le commit. Le catalogue est consultable sans opération de modification.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response
from sqlalchemy import func, select

from crin_serein.auth.dependencies import AcceptedUser, CsrfSession, Database
from crin_serein.auth.schemas import ErrorView
from crin_serein.auth.security import now_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.care.schemas import CareInput, CareTypeView, CareView
from crin_serein.care.search import care_search_condition
from crin_serein.care.services import owned_care, validate_care_type
from crin_serein.horses.models import Horse
from crin_serein.horses.services import owned_horse

router = APIRouter(
    tags=["Soins"],
    responses={status: {"model": ErrorView} for status in (401, 403, 404, 415, 422, 503)},
)


@router.get("/care-types", response_model=list[CareTypeView])
def list_care_types(database: Database, user: AcceptedUser) -> list[CareTypeView]:
    """Présenter le catalogue commun par libellé, uniquement après authentification."""
    types = database.scalars(select(CareType).order_by(func.lower(CareType.label), CareType.id))
    return [CareTypeView.model_validate(care_type) for care_type in types]


@router.get("/care-events", response_model=list[CareView])
def list_account_care_events(
    database: Database,
    user: AcceptedUser,
    horse_id: UUID | None = None,
    care_type_id: UUID | None = None,
    q: Annotated[str, Query(max_length=200, pattern=r"^[^\x00]*$")] = "",
) -> list[CareView]:
    """Regrouper les soins du seul responsable avec filtres et recherche cumulables.

    La jointure limite les lignes avant leur chargement. Un cheval filtré étranger
    reçoit le même refus qu'un cheval absent ; aucun identifiant de compte n'est accepté.
    """
    statement = (
        select(CareEvent)
        .join(Horse, Horse.id == CareEvent.horse_id)
        .where(Horse.owner_id == user.id)
    )
    if horse_id is not None:
        owned_horse(database, horse_id, user.id)
        statement = statement.where(CareEvent.horse_id == horse_id)
    if care_type_id is not None:
        validate_care_type(database, care_type_id)
        statement = statement.where(CareEvent.care_type_id == care_type_id)
    statement = statement.where(care_search_condition(q))
    events = database.scalars(
        statement.order_by(CareEvent.care_date.desc(), CareEvent.created_at.desc(), CareEvent.id)
    )
    return [CareView.model_validate(care) for care in events]


@router.get("/horses/{horse_id}/care-events", response_model=list[CareView])
def list_care_events(
    horse_id: UUID,
    database: Database,
    user: AcceptedUser,
    care_type_id: UUID | None = None,
    q: Annotated[str, Query(max_length=200, pattern=r"^[^\x00]*$")] = "",
) -> list[CareView]:
    """Lire le cheval autorisé puis trier les soins correspondant au type et à la recherche."""
    owned_horse(database, horse_id, user.id)
    statement = select(CareEvent).where(CareEvent.horse_id == horse_id)
    if care_type_id is not None:
        validate_care_type(database, care_type_id)
        statement = statement.where(CareEvent.care_type_id == care_type_id)
    statement = statement.where(care_search_condition(q))
    events = database.scalars(
        statement.order_by(CareEvent.care_date.desc(), CareEvent.created_at.desc(), CareEvent.id)
    )
    return [CareView.model_validate(care) for care in events]


@router.post("/horses/{horse_id}/care-events", response_model=CareView, status_code=201)
def create_care_event(
    horse_id: UUID,
    payload: CareInput,
    response: Response,
    database: Database,
    csrf: CsrfSession,
    user: AcceptedUser,
) -> CareView:
    """Rattacher le soin au cheval de l'URL et confirmer sa création après le commit."""
    owned_horse(database, horse_id, user.id)
    validate_care_type(database, payload.care_type_id, payload.end_date)
    now = now_utc()
    care = CareEvent(horse_id=horse_id, created_at=now, updated_at=now, **payload.model_dump())
    database.add(care)
    database.commit()
    database.refresh(care)
    response.headers["Location"] = f"/horses/{horse_id}/care-events/{care.id}"
    return CareView.model_validate(care)


@router.get("/horses/{horse_id}/care-events/{care_id}", response_model=CareView)
def read_care_event(
    horse_id: UUID, care_id: UUID, database: Database, user: AcceptedUser
) -> CareView:
    """Retourner seulement le soin lié au cheval demandé et au compte connecté."""
    return CareView.model_validate(owned_care(database, horse_id, care_id, user.id))


@router.put("/horses/{horse_id}/care-events/{care_id}", response_model=CareView)
def update_care_event(
    horse_id: UUID,
    care_id: UUID,
    payload: CareInput,
    database: Database,
    csrf: CsrfSession,
    user: AcceptedUser,
) -> CareView:
    """Remplacer les sept champs sans transférer le soin ni modifier sa date de création."""
    care = owned_care(database, horse_id, care_id, user.id)
    validate_care_type(database, payload.care_type_id, payload.end_date)
    for field, value in payload.model_dump().items():
        setattr(care, field, value)
    care.updated_at = now_utc()
    database.commit()
    database.refresh(care)
    return CareView.model_validate(care)


@router.delete("/horses/{horse_id}/care-events/{care_id}", status_code=204)
def delete_care_event(
    horse_id: UUID, care_id: UUID, database: Database, csrf: CsrfSession, user: AcceptedUser
) -> None:
    """Retirer uniquement le soin autorisé et attendre le commit avant le 204 sans corps."""
    care = owned_care(database, horse_id, care_id, user.id)
    database.delete(care)
    database.commit()
