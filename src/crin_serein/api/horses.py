"""Exposer la liste, l'ajout, la lecture, la modification et la suppression des chevaux.

Chaque requête exige un compte vérifié via les dépendances existantes. Les
mutations vérifient CSRF avant de prolonger la session. Toutes les recherches
incluent owner_id : une URL connue ne donne jamais accès à un autre carnet.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response

from crin_serein.auth.dependencies import AcceptedUser, CsrfSession, Database
from crin_serein.auth.schemas import ErrorView
from crin_serein.auth.security import now_utc
from crin_serein.horses.listing import HorseSexFilter, horse_options, horse_page
from crin_serein.horses.models import Horse
from crin_serein.horses.schemas import HorseInput, HorseListView, HorseOptionView, HorseView
from crin_serein.horses.services import owned_horse

router = APIRouter(
    prefix="/horses",
    tags=["Chevaux"],
    responses={status: {"model": ErrorView} for status in (401, 403, 404, 415, 422, 503)},
)


@router.get("", response_model=HorseListView)
def list_horses(
    database: Database,
    user: AcceptedUser,
    q: Annotated[str, Query(max_length=200, pattern=r"^[^\x00]*$")] = "",
    sex: HorseSexFilter | None = None,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> HorseListView:
    """Paginer le carnet autorisé par nom puis UUID, après tous les filtres."""
    return horse_page(database, user.id, q, sex, offset, limit)


@router.get("/options", response_model=list[HorseOptionView])
def list_horse_options(database: Database, user: AcceptedUser) -> list[HorseOptionView]:
    """Conserver tous les choix des soins, rappels et dépenses dans une lecture légère."""
    return horse_options(database, user.id)


@router.post("", response_model=HorseView, status_code=201)
def create_horse(
    payload: HorseInput,
    response: Response,
    database: Database,
    csrf: CsrfSession,
    user: AcceptedUser,
) -> HorseView:
    """Déduire le responsable de la session et confirmer la transaction avant le 201."""
    now = now_utc()
    horse = Horse(owner_id=user.id, created_at=now, updated_at=now, **payload.model_dump())
    database.add(horse)
    database.commit()
    database.refresh(horse)
    response.headers["Location"] = f"/horses/{horse.id}"
    return HorseView.model_validate(horse)


@router.get("/{horse_id}", response_model=HorseView)
def read_horse(horse_id: UUID, database: Database, user: AcceptedUser) -> HorseView:
    """Lire uniquement la fiche identifiée et appartenant au compte connecté."""
    return HorseView.model_validate(owned_horse(database, horse_id, user.id))


@router.put("/{horse_id}", response_model=HorseView)
def update_horse(
    horse_id: UUID,
    payload: HorseInput,
    database: Database,
    csrf: CsrfSession,
    user: AcceptedUser,
) -> HorseView:
    """Remplacer les champs de la fiche sans modifier son identifiant ni son responsable.

    L'absence d'un champ facultatif efface sa valeur. La date de création reste
    stable et updated_at reflète le dernier enregistrement confirmé. Une panne
    du commit est gérée par l'application sans annoncer de sauvegarde réussie.
    """
    horse = owned_horse(database, horse_id, user.id)
    for field, value in payload.model_dump().items():
        setattr(horse, field, value)
    horse.updated_at = now_utc()
    database.commit()
    database.refresh(horse)
    return HorseView.model_validate(horse)


@router.delete("/{horse_id}", status_code=204)
def delete_horse(horse_id: UUID, database: Database, csrf: CsrfSession, user: AcceptedUser) -> None:
    """Supprimer la fiche du responsable et ses soins, puis confirmer après le commit.

    La référence SQL CASCADE retire l'historique de cette fiche dans la même
    transaction. Un refus de propriété ou une panne conserve la fiche et ses
    soins sans confirmer de succès ; le compte et le catalogue sont conservés.
    """
    horse = owned_horse(database, horse_id, user.id)
    database.delete(horse)
    database.commit()
