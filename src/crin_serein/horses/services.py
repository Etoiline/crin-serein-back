"""Contrôler l'accès aux fiches et photos, les révisions et les ajouts liés au cheval.

Les appelants fournissent l'UUID du responsable issu de la session, jamais d'un champ de
formulaire. Le même refus couvre une fiche absente et une fiche étrangère, afin que la
connaissance d'un identifiant n'en révèle pas l'existence.
"""

from collections.abc import Mapping
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error
from crin_serein.horses.models import Horse
from crin_serein.horses.schemas import HorseView


def horse_not_found() -> HTTPException:
    """Conserver le même refus pour une fiche supprimée, inconnue ou appartenant à autrui."""
    return auth_error(
        404, "horse_not_found", "Ce cheval est introuvable ou vous n'avez pas accès à sa fiche."
    )


def owned_horse(database: Session, horse_id: UUID, owner_id: UUID) -> Horse:
    """Refuser de la même manière un cheval absent ou appartenant à autrui.

    Le filtre SQL précède toute restitution ou mutation. Le même contrôle est
    utilisé pour les opérations de fiche et pour l'historique de ses soins.
    """
    horse = database.scalar(select(Horse).where(Horse.id == horse_id, Horse.owner_id == owner_id))
    if horse is None:
        raise horse_not_found()
    return horse


def owned_horse_photo(database: Session, horse_id: UUID, owner_id: UUID) -> bytes:
    """Lire le WebP et vérifier son responsable dans une seule requête.

    Charger la fiche puis accéder à son attribut différé déclencherait une seconde
    lecture pour chaque image de la page. En sélectionnant directement les octets,
    la base applique le contrôle de propriété au moment de lire la photo et ne
    renvoie ni les notes ni les autres champs de la fiche.
    """
    row = database.execute(
        select(Horse.photo_data).where(Horse.id == horse_id, Horse.owner_id == owner_id)
    ).one_or_none()
    # Une lecture scalaire confondrait l'absence de ligne et une colonne NULL.
    # Seul le responsable d'une fiche existante peut savoir qu'elle est sans photo.
    if row is None:
        raise horse_not_found()
    photo = row[0]
    if photo is None:
        raise auth_error(404, "horse_not_found", "Aucune photo disponible pour ce cheval.")
    return photo


def reserve_horse_for_addition(database: Session, horse_id: UUID, owner_id: UUID) -> None:
    """Protéger l'ajout d'un soin ou d'un rappel individuel contre une suppression.

    L'UPDATE vérifie le responsable et verrouille uniquement la ligne du cheval.
    Si un DELETE a gagné, PostgreSQL attend sa fin puis ne renvoie aucune ligne.
    L'ajout s'arrête donc avant de référencer un cheval qui vient de disparaître.

    Si l'ajout gagne, le changement de révision empêche un ancien DELETE en
    attente d'effacer la nouvelle ligne par cascade. Un simple verrou ne ferait
    que retarder cet effacement. Deux ajouts légitimes peuvent se succéder sans
    devoir connaître la révision de la fiche.

    L'appelant garde la transaction ouverte jusqu'à l'insertion. Un refus métier
    ou un échec du commit annule aussi le changement de révision. Les champs du
    cheval et leur date de dernière modification restent inchangés.
    """
    reserved = database.scalar(
        update(Horse)
        .where(Horse.id == horse_id, Horse.owner_id == owner_id)
        .values(revision=uuid4())
        .returning(Horse.id)
    )
    if reserved is None:
        raise horse_not_found()


def horse_belongs_to(horse_id: UUID, owner_id: UUID) -> ColumnElement[bool]:
    """Inclure la propriété du cheval dans les écritures de ses soins et rappels.

    La sous-requête reste dans l'instruction SQL qui vérifie aussi le rattachement
    au cheval demandé. Elle évite une lecture de la fiche avant chaque suppression.
    """
    return select(Horse.id).where(Horse.id == horse_id, Horse.owner_id == owner_id).exists()


def horse_revision_conflict() -> HTTPException:
    """Inviter le responsable à relire la fiche avant de confirmer l'opération."""
    return auth_error(
        409,
        "horse_revision_conflict",
        "Cette fiche a été modifiée depuis sa lecture. Rechargez-la avant de continuer.",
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


def delete_owned_horse(database: Session, horse_id: UUID, owner_id: UUID, revision: UUID) -> None:
    """Déclencher les cascades uniquement si la fiche correspond à la confirmation.

    Un autre onglet peut enregistrer une nouvelle révision pendant l'attente du
    verrou. PostgreSQL réévalue le prédicat du DELETE sur la ligne alors courante.
    Sans ligne supprimée, les soins et rappels associés restent donc intacts.
    """
    removed = database.scalar(
        delete(Horse)
        .where(Horse.id == horse_id, Horse.owner_id == owner_id, Horse.revision == revision)
        .returning(Horse.id)
    )
    if removed is None:
        # Seule une fiche encore accessible peut produire un conflit. Un second
        # effacement et une fiche étrangère reçoivent le même 404 que la lecture.
        owned_horse(database, horse_id, owner_id)
        raise horse_revision_conflict()
