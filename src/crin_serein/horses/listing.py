"""Filtrer et paginer les fiches du responsable avant leur chargement en mémoire.

all_total compte le carnet avant filtres, tandis que total décrit la sélection affichée.
L'UUID départage les noms identiques pour stabiliser les pages ; les options lisent
seulement nom et identifiant sans reprendre les filtres de la liste.
"""

from typing import Literal
from uuid import UUID

from sqlalchemy import Select, and_, func, or_, select, true
from sqlalchemy.orm import Session

from crin_serein.core.search import SearchText, normalize_search_text
from crin_serein.horses.models import Horse
from crin_serein.horses.schemas import HorseListView, HorseOptionView, HorseView

HorseSexFilter = Literal["mare", "gelding", "stallion", "unknown"]


def _horse_count(database: Session, statement: Select[Horse]) -> int:
    """Compter les fiches avec les mêmes filtres, avant le tri et la pagination.

    Une sous-requête construite depuis le modèle inclurait toutes ses colonnes,
    même la photo différée. Remplacer les colonnes par COUNT(*) conserve la
    table et les conditions du carnet sans demander les octets de chaque image.
    """
    count = statement.with_only_columns(func.count(), maintain_column_froms=True)
    return database.scalar(count) or 0


def horse_page(
    database: Session,
    owner_id: UUID,
    search: str,
    sex: HorseSexFilter | None,
    offset: int,
    limit: int,
) -> HorseListView:
    """Appliquer propriété, recherche et sexe avant les deux compteurs et la limite SQL."""
    statement = select(Horse).where(Horse.owner_id == owner_id)
    all_total = _horse_count(database, statement)
    if sex is not None:
        statement = statement.where(Horse.sex.is_(None) if sex == "unknown" else Horse.sex == sex)
    words = dict.fromkeys(normalize_search_text(search).split())
    fields = [SearchText(Horse.name), SearchText(Horse.breed), SearchText(Horse.notes)]
    statement = statement.where(
        and_(
            true(),
            *(or_(*(field.contains(word, autoescape=True) for field in fields)) for word in words),
        )
    )
    total = _horse_count(database, statement) if sex or words else all_total
    rows = database.scalars(
        statement.order_by(func.lower(Horse.name), Horse.id).offset(offset).limit(limit)
    )
    return HorseListView(
        items=[HorseView.model_validate(horse) for horse in rows],
        total=total,
        all_total=all_total,
        offset=offset,
        limit=limit,
    )


def horse_options(database: Session, owner_id: UUID) -> list[HorseOptionView]:
    """Lire uniquement identifiant et nom ; aucun filtre d'une page ne réduit les choix."""
    rows = database.execute(
        select(Horse.id, Horse.name)
        .where(Horse.owner_id == owner_id)
        .order_by(func.lower(Horse.name), Horse.id)
    )
    return [HorseOptionView(id=identifier, name=name) for identifier, name in rows]
