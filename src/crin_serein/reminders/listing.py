"""Paginer et agréger les échéances effectives en SQL, avant de charger les lignes.

Les règles spécifiques remplacent les règles générales, sans retirer les rappels
ponctuels. Les dates calculées restent synchronisées avec le dernier soin réel.

L'union SQL garde les rappels ponctuels et retire uniquement l'héritage remplacé par une
exception. Le résumé mensuel et le compteur des règles sans date partagent le même
calcul des échéances. Deux aperçus par jour suffisent à la grille, la liste paginée
reste disponible pour les journées plus chargées.
"""

from calendar import monthrange
from datetime import date
from typing import Any
from uuid import UUID, uuid5

from sqlalchemy import Date, and_, case, exists, func, literal, or_, select, union_all
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.expression import FunctionElement
from sqlalchemy.sql.selectable import CTE

from crin_serein.care.models import CareEvent
from crin_serein.horses.models import Horse
from crin_serein.reminders.models import CareReminder, GeneralCareReminder
from crin_serein.reminders.schemas import (
    ReminderCalendarDay,
    ReminderCalendarView,
    ReminderListView,
    ReminderView,
)


class NextReminderDate(FunctionElement[date]):
    """Exprimer le même ajout calendaire que les aperçus, avec une borne à l'an 9999."""

    type = Date()
    inherit_cache = True


@compiles(NextReminderDate, "postgresql")
def postgres_next_date(element: NextReminderDate, compiler: SQLCompiler, **kw: Any) -> str:
    """Utiliser les intervalles natifs, qui rabattent le 31 et le 29 février si nécessaire."""
    last, interval, unit = [compiler.process(arg, **kw) for arg in element.clauses]
    shifted = (
        f"({last} + {interval} * CASE {unit} "
        "WHEN 'days' THEN INTERVAL '1 day' WHEN 'weeks' THEN INTERVAL '7 days' "
        "WHEN 'months' THEN INTERVAL '1 month' WHEN 'years' THEN INTERVAL '1 year' END)::date"
    )
    return f"(CASE WHEN {shifted} <= DATE '9999-12-31' THEN {shifted} END)"


@compiles(NextReminderDate, "sqlite")
def sqlite_next_date(element: NextReminderDate, compiler: SQLCompiler, **kw: Any) -> str:
    """Garder les tests SQLite fidèles sans dépendre du modificateur récent floor."""
    last, interval, unit = [compiler.process(arg, **kw) for arg in element.clauses]
    months = f"({interval} * CASE {unit} WHEN 'years' THEN 12 ELSE 1 END)"
    first = f"date({last}, 'start of month', printf('+%d months', {months}))"
    # Décembre 9999 possède 31 jours, même si son mois suivant dépasse SQLite.
    end_day = f"coalesce(cast(strftime('%d', date({first}, '+1 month', '-1 day')) as integer), 31)"
    day = f"min(cast(strftime('%d', {last}) as integer), {end_day}) - 1"
    days = f"({interval} * CASE {unit} WHEN 'weeks' THEN 7 ELSE 1 END)"
    return (
        f"(CASE WHEN {unit} IN ('months', 'years') "
        f"THEN date({first}, printf('+%d days', {day})) "
        f"ELSE date({last}, printf('+%d days', {days})) END)"
    )


def effective_reminder_rows(
    owner_id: UUID,
    horse_id: UUID | None = None,
    care_type_id: UUID | None = None,
    *,
    punctual_range: tuple[date, date] | None = None,
) -> CTE:
    """Réunir les sources autorisées puis calculer la date avant tri, filtres et limites."""
    care = (
        select(
            CareEvent.horse_id,
            CareEvent.care_type_id,
            func.max(CareEvent.care_date).label("last_care_date"),
        )
        .join(Horse, Horse.id == CareEvent.horse_id)
        .where(Horse.owner_id == owner_id)
        .group_by(CareEvent.horse_id, CareEvent.care_type_id)
    )
    if horse_id is not None:
        care = care.where(CareEvent.horse_id == horse_id)
    if care_type_id is not None:
        care = care.where(CareEvent.care_type_id == care_type_id)
    # Les règles spécifiques et héritées ont besoin du même dernier soin.
    # Une expression commune évite de répéter l'agrégation de l'historique
    # dans les deux branches de l'union.
    latest = care.cte("latest_care")
    individual = (
        select(
            CareReminder.id.label("record_id"),
            CareReminder.horse_id,
            CareReminder.care_type_id,
            CareReminder.automatic,
            CareReminder.due_date.label("manual_date"),
            CareReminder.frequency_interval,
            CareReminder.frequency_unit,
            CareReminder.created_at,
            CareReminder.updated_at,
            CareReminder.revision,
            case((CareReminder.automatic, latest.c.last_care_date), else_=None).label(
                "last_care_date"
            ),
            case((CareReminder.automatic, GeneralCareReminder.id), else_=None).label(
                "general_reminder_id"
            ),
            case((CareReminder.automatic, "specific"), else_="punctual").label("source"),
        )
        .join(Horse, Horse.id == CareReminder.horse_id)
        .outerjoin(
            latest,
            and_(
                latest.c.horse_id == CareReminder.horse_id,
                latest.c.care_type_id == CareReminder.care_type_id,
            ),
        )
        .outerjoin(
            GeneralCareReminder,
            and_(
                GeneralCareReminder.owner_id == Horse.owner_id,
                GeneralCareReminder.care_type_id == CareReminder.care_type_id,
            ),
        )
        .where(Horse.owner_id == owner_id)
    )
    if punctual_range is not None:
        # La date d'un rappel ponctuel est déjà connue en base. On peut donc
        # écarter les autres mois avant l'union. Les règles automatiques doivent
        # toutes rester candidates, y compris celles qui attendent un premier soin
        # ou remplacent une règle générale dont la date serait différente.
        individual = individual.where(
            or_(CareReminder.automatic, CareReminder.due_date.between(*punctual_range))
        )
    inherited = (
        select(
            GeneralCareReminder.id.label("record_id"),
            Horse.id.label("horse_id"),
            GeneralCareReminder.care_type_id,
            literal(True).label("automatic"),
            literal(None, Date()).label("manual_date"),
            GeneralCareReminder.frequency_interval,
            GeneralCareReminder.frequency_unit,
            GeneralCareReminder.created_at,
            GeneralCareReminder.updated_at,
            GeneralCareReminder.revision,
            latest.c.last_care_date,
            GeneralCareReminder.id.label("general_reminder_id"),
            literal("general").label("source"),
        )
        .select_from(Horse)
        .join(GeneralCareReminder, GeneralCareReminder.owner_id == Horse.owner_id)
        .outerjoin(
            latest,
            and_(
                latest.c.horse_id == Horse.id,
                latest.c.care_type_id == GeneralCareReminder.care_type_id,
            ),
        )
        .where(
            Horse.owner_id == owner_id,
            ~exists(
                select(CareReminder.id)
                .where(
                    CareReminder.horse_id == Horse.id,
                    CareReminder.care_type_id == GeneralCareReminder.care_type_id,
                    CareReminder.automatic.is_(True),
                )
                .correlate(Horse, GeneralCareReminder)
            ),
        )
    )
    if horse_id is not None:
        individual = individual.where(CareReminder.horse_id == horse_id)
        inherited = inherited.where(Horse.id == horse_id)
    if care_type_id is not None:
        individual = individual.where(CareReminder.care_type_id == care_type_id)
        inherited = inherited.where(GeneralCareReminder.care_type_id == care_type_id)
    sources = union_all(individual, inherited).cte("reminder_sources")
    due_date = case(
        (
            sources.c.automatic,
            NextReminderDate(
                sources.c.last_care_date, sources.c.frequency_interval, sources.c.frequency_unit
            ),
        ),
        else_=sources.c.manual_date,
    ).label("due_date")
    return select(sources, due_date).cte("scheduled_reminders")


def reminder_order(rows: CTE) -> tuple[ColumnElement[Any], ...]:
    """Départager toutes les égalités par la règle source, le cheval et le mode."""
    return (
        rows.c.due_date.is_(None),
        rows.c.due_date,
        rows.c.created_at,
        rows.c.record_id,
        rows.c.horse_id,
        rows.c.source,
    )


def row_view(row: dict[str, Any]) -> ReminderView:
    """Conserver l'identité UUID5 des héritages et distinguer attente et dépassement."""
    return ReminderView.model_validate(
        {
            **row,
            "id": uuid5(row["record_id"], str(row["horse_id"]))
            if row["source"] == "general"
            else row["record_id"],
            "calculation_error": "date_out_of_range"
            if row["automatic"] and row["last_care_date"] is not None and row["due_date"] is None
            else None,
        }
    )


def reminder_page(
    database: Session,
    owner_id: UUID,
    horse_id: UUID | None,
    care_type_id: UUID | None,
    offset: int,
    limit: int,
    due_date: date | None = None,
    undated: bool = False,
) -> ReminderListView:
    """Compter toute la sélection avant de charger seulement une page de rappels."""
    rows = effective_reminder_rows(owner_id, horse_id, care_type_id)
    statement = select(rows)
    if due_date is not None:
        statement = statement.where(rows.c.due_date == due_date)
    elif undated:
        statement = statement.where(rows.c.due_date.is_(None))
    total = database.scalar(select(func.count()).select_from(statement.subquery())) or 0
    page = database.execute(
        statement.order_by(*reminder_order(rows)).offset(offset).limit(limit)
    ).mappings()
    return ReminderListView(
        items=[row_view(dict(row)) for row in page], total=total, offset=offset, limit=limit
    )


def reminder_calendar(
    database: Session,
    owner_id: UUID,
    horse_id: UUID | None,
    care_type_id: UUID | None,
    month: str,
) -> ReminderCalendarView:
    """Lire le résumé du mois et le nombre de rappels sans date en une seule instruction.

    Les deux résultats utilisent les mêmes échéances filtrées par responsable, cheval
    et type. Une correction de soin concurrente ne peut donc pas faire compter une
    règle à la fois dans une journée et parmi les rappels sans date.
    """
    year, number = map(int, month.split("-"))
    # Deux bornes inclusives permettent aussi de consulter décembre 9999
    # sans construire le premier jour du mois suivant.
    bounds = date(year, number, 1), date(year, number, monthrange(year, number)[1])
    rows = effective_reminder_rows(owner_id, horse_id, care_type_id, punctual_range=bounds)
    undated = (
        select(func.count().label("undated_total"))
        .select_from(rows)
        .where(rows.c.due_date.is_(None))
        .subquery("undated_reminders")
    )
    # Seules les échéances du mois participent au classement. La fenêtre compte
    # la journée entière avant de retenir les deux premières lignes dans le même
    # ordre que la liste paginée. Les rappels sans date n'ont pas besoin de tri.
    ranked = (
        select(
            rows,
            func.count().over(partition_by=rows.c.due_date).label("day_total"),
            func.row_number()
            .over(partition_by=rows.c.due_date, order_by=reminder_order(rows))
            .label("position"),
        )
        .where(rows.c.due_date.between(*bounds))
        .cte("ranked_reminders")
    )
    # COUNT(*) fournit toujours une ligne. Partir de celle-ci et garder la
    # limite dans le ON préserve le compteur même si aucun jour n'a de rappel.
    statement = (
        select(undated.c.undated_total, ranked)
        .select_from(undated)
        .outerjoin(ranked, ranked.c.position <= 2)
        .order_by(ranked.c.due_date, ranked.c.position)
    )
    days: dict[date, ReminderCalendarDay] = {}
    undated_total = 0
    for row in database.execute(statement).mappings():
        undated_total = row["undated_total"]
        day = row["due_date"]
        if day is None:
            # Mois vide, seule la partie compteur de la jointure est renseignée.
            continue
        if day not in days:
            days[day] = ReminderCalendarDay(day=day, total=row["day_total"], items=[])
        days[day].items.append(row_view(dict(row)))
    return ReminderCalendarView(month=month, days=list(days.values()), undated_total=undated_total)
