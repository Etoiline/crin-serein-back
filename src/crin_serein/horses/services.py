"""Partager le contrôle SQL du responsable entre les chevaux et leurs soins.

Les appelants fournissent l'UUID du responsable issu de la session, jamais d'un champ de
formulaire. Le même refus couvre une fiche absente et une fiche étrangère, afin que la
connaissance d'un identifiant n'en révèle pas l'existence.
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from crin_serein.auth.services import auth_error
from crin_serein.horses.models import Horse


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
