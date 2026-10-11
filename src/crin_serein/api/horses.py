"""Exposer la liste, l'ajout, la lecture, la modification et la suppression des chevaux.

Chaque requête exige un compte vérifié via les dépendances existantes. Les
mutations vérifient CSRF avant de prolonger la session. Toutes les recherches
incluent owner_id : une URL connue ne donne jamais accès à un autre carnet.
"""

from uuid import UUID

from fastapi import APIRouter, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crin_serein.auth.dependencies import CsrfSession, CurrentUser, Database
from crin_serein.auth.schemas import ErrorView
from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error
from crin_serein.horses.models import Horse
from crin_serein.horses.schemas import HorseInput, HorseView

router = APIRouter(
    prefix="/horses",
    tags=["Chevaux"],
    responses={status: {"model": ErrorView} for status in (401, 403, 404, 415, 422, 503)},
)


def owned_horse(database: Session, horse_id: UUID, owner_id: UUID) -> Horse:
    """Refuser de la même manière un cheval absent ou appartenant à autrui.

    Le filtre SQL précède toute restitution ou mutation. Cela évite également
    de charger une fiche étrangère en mémoire et de révéler son existence.
    """
    horse = database.scalar(select(Horse).where(Horse.id == horse_id, Horse.owner_id == owner_id))
    if horse is None:
        raise auth_error(
            404, "horse_not_found", "Ce cheval est introuvable ou vous n'avez pas accès à sa fiche."
        )
    return horse


@router.get("", response_model=list[HorseView])
def list_horses(database: Database, user: CurrentUser) -> list[HorseView]:
    """Lister le carnet du responsable par nom puis UUID pour départager les homonymes."""
    horses = database.scalars(
        select(Horse).where(Horse.owner_id == user.id).order_by(func.lower(Horse.name), Horse.id)
    )
    return [HorseView.model_validate(horse) for horse in horses]


@router.post("", response_model=HorseView, status_code=201)
def create_horse(
    payload: HorseInput,
    response: Response,
    database: Database,
    csrf: CsrfSession,
    user: CurrentUser,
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
def read_horse(horse_id: UUID, database: Database, user: CurrentUser) -> HorseView:
    """Lire uniquement la fiche identifiée et appartenant au compte connecté."""
    return HorseView.model_validate(owned_horse(database, horse_id, user.id))


@router.put("/{horse_id}", response_model=HorseView)
def update_horse(
    horse_id: UUID,
    payload: HorseInput,
    database: Database,
    csrf: CsrfSession,
    user: CurrentUser,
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
def delete_horse(horse_id: UUID, database: Database, csrf: CsrfSession, user: CurrentUser) -> None:
    """Supprimer uniquement la fiche du responsable et confirmer après le commit.

    Aucun archivage ni effacement implicite du compte n'est introduit. Un refus
    de propriété ou une panne conserve la fiche et ne renvoie jamais un succès.
    """
    horse = owned_horse(database, horse_id, user.id)
    database.delete(horse)
    database.commit()
