"""Exposer le catalogue, la vue regroupée et le parcours des soins par cheval.

Les lectures privées et les mutations réutilisent les sessions existantes.
Les droits sont vérifiés en SQL, les écritures exigent le CSRF et la réussite
HTTP attend le commit. Le catalogue est consultable sans opération de modification.

La vue regroupée et l'historique d'un cheval partagent les mêmes filtres et règles
d'accès. Les dépenses utilisent leurs propres agrégats SQL : le total financier ne
dépend pas du nombre de lignes affichées dans une page d'historique.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response
from sqlalchemy import func, insert, select

from crin_serein.api import DeleteRevision
from crin_serein.auth.dependencies import AcceptedUser, AuthSettings, CsrfSession, Database
from crin_serein.auth.schemas import ErrorView
from crin_serein.auth.security import now_utc
from crin_serein.care.expenses import care_expenses
from crin_serein.care.models import CareEvent, CareType
from crin_serein.care.schemas import (
    CareExpensesView,
    CareInput,
    CareListView,
    CareTypeView,
    CareUpdateInput,
    CareView,
)
from crin_serein.care.services import (
    care_history_page,
    care_history_query,
    care_revision_conflict,
    delete_owned_care,
    owned_care,
    update_owned_care,
    validate_care_type,
)
from crin_serein.demo.limits import DemoWriter, ensure_demo_capacity
from crin_serein.horses.services import reserve_horse_for_addition

router = APIRouter(
    tags=["Soins"],
    responses={status: {"model": ErrorView} for status in (401, 403, 404, 409, 415, 422, 429, 503)},
)


@router.get("/care-types", response_model=list[CareTypeView])
def list_care_types(database: Database, user: AcceptedUser) -> list[CareTypeView]:
    """Présenter le catalogue commun par libellé, uniquement après authentification."""
    types = database.scalars(select(CareType).order_by(func.lower(CareType.label), CareType.id))
    return [CareTypeView.model_validate(care_type) for care_type in types]


@router.get("/care-events", response_model=CareListView)
def list_account_care_events(
    database: Database,
    user: AcceptedUser,
    horse_id: UUID | None = None,
    care_type_id: UUID | None = None,
    q: Annotated[str, Query(max_length=200, pattern=r"^[^\x00]*$")] = "",
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    year: Annotated[int | None, Query(ge=1, le=9999)] = None,
    month: Annotated[int | None, Query(ge=1, le=12)] = None,
) -> CareListView:
    """Paginer les soins du seul responsable après les filtres et la recherche."""
    statement = care_history_query(database, user.id, horse_id, care_type_id, q, year, month)
    return care_history_page(database, statement, offset, limit)


@router.get("/care-events/expenses", response_model=CareExpensesView)
def read_care_expenses(
    database: Database,
    user: AcceptedUser,
    year: Annotated[int, Query(ge=1, le=9999)],
    horse_id: UUID | None = None,
    care_type_id: UUID | None = None,
) -> CareExpensesView:
    """Calculer tous les montants de la sélection, indépendamment de la pagination."""
    return care_expenses(database, user.id, year, horse_id, care_type_id)


@router.get("/horses/{horse_id}/care-events", response_model=CareListView)
def list_care_events(
    horse_id: UUID,
    database: Database,
    user: AcceptedUser,
    care_type_id: UUID | None = None,
    q: Annotated[str, Query(max_length=200, pattern=r"^[^\x00]*$")] = "",
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    year: Annotated[int | None, Query(ge=1, le=9999)] = None,
    month: Annotated[int | None, Query(ge=1, le=12)] = None,
) -> CareListView:
    """Paginer le cheval autorisé avec le même comptage et le même tri que la vue globale."""
    statement = care_history_query(database, user.id, horse_id, care_type_id, q, year, month)
    return care_history_page(database, statement, offset, limit)


@router.post("/horses/{horse_id}/care-events", response_model=CareView, status_code=201)
def create_care_event(
    horse_id: UUID,
    payload: CareInput,
    response: Response,
    database: Database,
    csrf: CsrfSession,
    user: DemoWriter,
    settings: AuthSettings,
) -> CareView:
    """Rattacher le soin au cheval de l'URL et confirmer sa création après le commit."""
    # La vérification du propriétaire protège aussi la fiche jusqu'au commit.
    # Si le type ou le quota est refusé, la transaction entière sera annulée.
    reserve_horse_for_addition(database, horse_id, user.id)
    validate_care_type(database, payload.care_type_id, payload.end_date)
    ensure_demo_capacity(database, settings, user.id, "care")
    now = now_utc()
    # RETURNING fournit les valeurs réellement écrites, y compris les UUID.
    # Préparer la réponse sous verrou évite une relecture après le commit,
    # quand une nouvelle suppression autorisée pourrait déjà avoir retiré le soin.
    care = database.scalars(
        insert(CareEvent)
        .values(horse_id=horse_id, created_at=now, updated_at=now, **payload.model_dump())
        .returning(CareEvent)
    ).one()
    result = CareView.model_validate(care)
    database.commit()
    response.headers["Location"] = f"/horses/{horse_id}/care-events/{result.id}"
    return result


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
    payload: CareUpdateInput,
    database: Database,
    csrf: CsrfSession,
    user: DemoWriter,
) -> CareView:
    """Remplacer les champs du soin si la révision lue est encore courante."""
    if owned_care(database, horse_id, care_id, user.id).revision != payload.revision:
        raise care_revision_conflict()
    validate_care_type(database, payload.care_type_id, payload.end_date)
    return update_owned_care(
        database,
        horse_id,
        care_id,
        user.id,
        payload.revision,
        payload.model_dump(exclude={"revision"}),
    )


@router.delete("/horses/{horse_id}/care-events/{care_id}", status_code=204)
def delete_care_event(
    horse_id: UUID,
    care_id: UUID,
    revision: DeleteRevision,
    database: Database,
    csrf: CsrfSession,
    user: DemoWriter,
) -> None:
    """Retirer le soin à la révision confirmée et attendre le commit avant le 204."""
    delete_owned_care(database, horse_id, care_id, user.id, revision)
    database.commit()
