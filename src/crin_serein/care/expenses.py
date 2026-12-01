"""Agréger les dépenses en SQL indépendamment des pages de l'historique des soins.

Seules douze sommes et les années disponibles quittent la base. Les filtres de
propriété précèdent les agrégats ; les montants restent des Decimal au centime.

Un soin sans prix ne devient pas un soin gratuit : son absence de montant reste
distinguée d'un zéro explicite. Le regroupement mensuel utilise la date du soin, y
compris pour le début d'une cure, afin de rester cohérent avec les liens vers
l'historique.
"""

from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import extract, func, select
from sqlalchemy.orm import Session

from crin_serein.care.models import CareEvent
from crin_serein.care.schemas import CareExpenseMonth, CareExpensesView
from crin_serein.care.services import validate_care_type
from crin_serein.horses.models import Horse
from crin_serein.horses.services import owned_horse


def care_expenses(
    database: Session,
    owner_id: UUID,
    year: int,
    horse_id: UUID | None,
    care_type_id: UUID | None,
) -> CareExpensesView:
    """Affecter le prix au mois de début du soin, sans répartir les cures."""
    if horse_id is not None:
        owned_horse(database, horse_id, owner_id)
    if care_type_id is not None:
        validate_care_type(database, care_type_id)
    month = extract("month", CareEvent.care_date)
    statement = (
        select(month, func.sum(CareEvent.price), func.count(), func.count(CareEvent.price))
        .join(Horse, Horse.id == CareEvent.horse_id)
        .where(
            Horse.owner_id == owner_id,
            CareEvent.care_date >= date(year, 1, 1),
            CareEvent.care_date <= date(year, 12, 31),
        )
        .group_by(month)
    )
    if horse_id is not None:
        statement = statement.where(CareEvent.horse_id == horse_id)
    if care_type_id is not None:
        statement = statement.where(CareEvent.care_type_id == care_type_id)
    months = {
        int(number): CareExpenseMonth(
            month=int(number),
            total=total if total is not None else Decimal("0.00"),
            care_count=count,
            priced_count=priced_count,
        )
        for number, total, count, priced_count in database.execute(statement)
    }
    # Les années de tout le compte restent proposées même avec un filtre actif.
    care_year = extract("year", CareEvent.care_date)
    years = database.scalars(
        select(care_year)
        .join(Horse, Horse.id == CareEvent.horse_id)
        .where(Horse.owner_id == owner_id)
        .distinct()
        .order_by(care_year.desc())
    )
    return CareExpensesView(
        year=year,
        years=[int(value) for value in years],
        months=[
            months.get(
                number,
                CareExpenseMonth(month=number, total=Decimal("0.00"), care_count=0, priced_count=0),
            )
            for number in range(1, 13)
        ],
    )
