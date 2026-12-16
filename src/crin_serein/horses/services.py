"""Contrôler la propriété des fiches et confirmer leurs modifications par révision.

Les appelants fournissent l'UUID du responsable issu de la session, jamais d'un champ de
formulaire. Le même refus couvre une fiche absente et une fiche étrangère, afin que la
connaissance d'un identifiant n'en révèle pas l'existence.
"""

from collections.abc import Mapping
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error
from crin_serein.horses.models import Horse
from crin_serein.horses.schemas import HorseView


def owned_horse(database: Session, horse_id: UUID, owner_id: UUID) -> Horse:
    """Refuser de la même manière un cheval absent ou appartenant à autrui.

    Le filtre SQL précède toute restitution ou mutation. Le même contrôle est
    utilisé pour les opérations de fiche et pour l'historique de ses soins.
    """
    horse = database.scalar(select(Horse).where(Horse.id == horse_id, Horse.owner_id == owner_id))
    if horse is None:
        raise auth_error(
            404, "horse_not_found", "Ce cheval est introuvable ou vous n'avez pas accès à sa fiche."
        )
    return horse


def horse_revision_conflict() -> HTTPException:
    """Signaler qu'une fiche autorisée doit être relue avant modification."""
    return auth_error(
        409,
        "horse_revision_conflict",
        "Cette fiche a été modifiée depuis sa lecture. Rechargez-la avant d’enregistrer.",
    )


def update_owned_horse(
    database: Session,
    horse_id: UUID,
    owner_id: UUID,
    revision: UUID,
    changes: Mapping[str, object],
) -> HorseView:
    """Confirmer le remplacement seulement si la révision d'origine est encore courante."""
    # La vérification et le remplacement doivent rester dans la même instruction.
    # PostgreSQL réévalue le filtre après une écriture concurrente sur la ligne.
    saved = database.scalars(
        update(Horse)
        .where(Horse.id == horse_id, Horse.owner_id == owner_id, Horse.revision == revision)
        .values(**changes, revision=uuid4(), updated_at=now_utc())
        .returning(Horse)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if saved is None:
        owned_horse(database, horse_id, owner_id)
        raise horse_revision_conflict()
    # Capturer cette écriture pendant la transaction. Une relecture après le commit
    # pourrait retourner les valeurs d'une autre sauvegarde déjà intervenue.
    result = HorseView.model_validate(saved)
    database.commit()
    return result
