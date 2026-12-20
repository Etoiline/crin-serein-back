"""Configurer et consulter les rappels du seul compte connecté avec protections privées.

Les écritures attendent le commit et exigent le CSRF. Un ajout ne remplace jamais
un réglage existant ; les dates automatiques suivent les derniers soins correspondants.

Les aperçus, pages et résumés mensuels décrivent les échéances effectives après
application des règles générales et des exceptions. Créer un rappel n'ajoute pas
d'intervention à l'historique des soins.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy import and_, func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crin_serein.api import DeleteRevision
from crin_serein.auth.dependencies import AcceptedUser, AuthSettings, CsrfSession, Database
from crin_serein.auth.models import User
from crin_serein.auth.schemas import ErrorView
from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error
from crin_serein.care.models import CareEvent
from crin_serein.care.services import validate_care_type
from crin_serein.demo.limits import DemoWriter, ensure_demo_capacity
from crin_serein.horses.models import Horse
from crin_serein.horses.services import owned_horse, reserve_horse_for_addition
from crin_serein.reminders.listing import reminder_calendar, reminder_page
from crin_serein.reminders.models import CareReminder, GeneralCareReminder
from crin_serein.reminders.schemas import (
    AutomaticReminderInput,
    FrequencyUnit,
    GeneralReminderResult,
    GeneralReminderUpdateInput,
    GeneralReminderView,
    HorseReminderSchedule,
    ReminderCalendarView,
    ReminderInput,
    ReminderListView,
    ReminderSchedule,
    ReminderUpdateInput,
    ReminderView,
)
from crin_serein.reminders.services import (
    automatic_schedule,
    check_automatic_conflict,
    delete_owned_general_reminder,
    delete_owned_reminder,
    effective_reminders,
    latest_care_date,
    owned_reminder,
    reminder_view,
    update_owned_general_reminder,
    update_owned_reminder,
)

router = APIRouter(
    tags=["Rappels"],
    responses={status: {"model": ErrorView} for status in (401, 403, 404, 409, 415, 422, 429, 503)},
)


@contextmanager
def reminder_write(database: Session) -> Iterator[None]:
    """Traduire un doublon détecté pendant l'insertion, la modification ou le commit."""
    try:
        yield
        database.commit()
    except IntegrityError as error:
        database.rollback()
        constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        if constraint == "uq_general_care_reminders_owner_type":
            raise auth_error(
                409,
                "general_reminder_already_configured",
                "Un rappel automatique général existe déjà pour ce type de soin. "
                "Ouvrez les réglages généraux des rappels pour le modifier.",
            ) from None
        if constraint == "uq_care_reminders_automatic":
            raise auth_error(
                409,
                "reminder_already_configured",
                "Un rappel automatique existe déjà pour ce cheval et ce type de soin. "
                "Ouvrez-le dans la liste des rappels pour le modifier.",
            ) from None
        raise


@router.get("/care-reminders", response_model=ReminderListView)
def list_reminders(
    database: Database,
    user: AcceptedUser,
    horse_id: UUID | None = None,
    care_type_id: UUID | None = None,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    due_date: date | None = None,
    undated: bool = False,
) -> ReminderListView:
    """Paginer les dates calculées, avec un filtre de journée ou de rappels sans date."""
    if due_date is not None and undated:
        raise HTTPException(
            422,
            detail={
                "code": "validation_error",
                "message": "Choisissez une journée ou les rappels sans date.",
                "fields": ["due_date", "undated"],
            },
        )
    if horse_id is not None:
        owned_horse(database, horse_id, user.id)
    if care_type_id is not None:
        validate_care_type(database, care_type_id)
    return reminder_page(
        database, user.id, horse_id, care_type_id, offset, limit, due_date, undated
    )


@router.get("/care-reminders/calendar", response_model=ReminderCalendarView)
def read_reminder_calendar(
    database: Database,
    user: AcceptedUser,
    month: Annotated[
        str,
        Query(pattern=r"^([1-9][0-9]{3}|0[1-9][0-9]{2}|00[1-9][0-9]|000[1-9])-(0[1-9]|1[0-2])$"),
    ],
    horse_id: UUID | None = None,
    care_type_id: UUID | None = None,
) -> ReminderCalendarView:
    """Restituer le mois affiché sans charger tous les rappels du compte."""
    if horse_id is not None:
        owned_horse(database, horse_id, user.id)
    if care_type_id is not None:
        validate_care_type(database, care_type_id)
    return reminder_calendar(database, user.id, horse_id, care_type_id, month)


@router.get("/care-reminders/general", response_model=list[GeneralReminderView])
def list_general_reminders(database: Database, user: AcceptedUser) -> list[GeneralReminderView]:
    """Présenter aussi une règle commune lorsque tous les chevaux ont une exception."""
    return [
        GeneralReminderView.model_validate(rule)
        for rule in database.scalars(
            select(GeneralCareReminder)
            .where(GeneralCareReminder.owner_id == user.id)
            .order_by(GeneralCareReminder.created_at, GeneralCareReminder.id)
        )
    ]


@router.delete("/care-reminders/general/{reminder_id}", status_code=204)
def delete_general_reminder(
    reminder_id: UUID,
    revision: DeleteRevision,
    database: Database,
    csrf: CsrfSession,
    user: DemoWriter,
) -> Response:
    """Retirer la règle commune confirmée en préservant les exceptions et dates ponctuelles."""
    delete_owned_general_reminder(database, reminder_id, user.id, revision)
    database.commit()
    return Response(status_code=204)


@router.get("/horses/{horse_id}/care-reminders/preview", response_model=ReminderSchedule)
def preview_reminder(
    horse_id: UUID,
    care_type_id: UUID,
    frequency_interval: Annotated[int, Query(ge=1, le=999)],
    frequency_unit: FrequencyUnit,
    database: Database,
    user: AcceptedUser,
) -> ReminderSchedule:
    """Montrer le calcul avant l'enregistrement, après vérification des références privées."""
    owned_horse(database, horse_id, user.id)
    validate_care_type(database, care_type_id)
    return automatic_schedule(
        latest_care_date(database, horse_id, care_type_id), frequency_interval, frequency_unit
    )


@router.get("/care-reminders/preview", response_model=list[HorseReminderSchedule])
def preview_all_reminders(
    care_type_id: UUID,
    frequency_interval: Annotated[int, Query(ge=1, le=999)],
    frequency_unit: FrequencyUnit,
    database: Database,
    user: AcceptedUser,
) -> list[HorseReminderSchedule]:
    """Calculer une date indépendante pour chaque cheval actuel du seul responsable."""
    validate_care_type(database, care_type_id)
    overrides = {
        reminder.horse_id: reminder
        for reminder in database.scalars(
            select(CareReminder)
            .join(Horse, Horse.id == CareReminder.horse_id)
            .where(
                Horse.owner_id == user.id,
                CareReminder.care_type_id == care_type_id,
                CareReminder.automatic.is_(True),
            )
        )
    }
    statement = (
        select(Horse, func.max(CareEvent.care_date))
        .outerjoin(
            CareEvent, and_(CareEvent.horse_id == Horse.id, CareEvent.care_type_id == care_type_id)
        )
        .where(Horse.owner_id == user.id)
        .group_by(Horse.id)
        .order_by(func.lower(Horse.name), Horse.id)
    )
    views = []
    for horse, last_date in database.execute(statement):
        override = overrides.get(horse.id)
        schedule = (
            reminder_view(override, last_date)
            if override
            else automatic_schedule(last_date, frequency_interval, frequency_unit)
        )
        views.append(
            HorseReminderSchedule(
                horse_id=horse.id,
                horse_name=horse.name,
                source="specific" if override else "general",
                last_care_date=schedule.last_care_date,
                due_date=schedule.due_date,
                calculation_error=schedule.calculation_error,
            )
        )
    return views


@router.post("/care-reminders/automatic", response_model=GeneralReminderResult)
def configure_all_reminders(
    payload: AutomaticReminderInput,
    database: Database,
    csrf: CsrfSession,
    user: DemoWriter,
    settings: AuthSettings,
) -> GeneralReminderResult:
    """Créer le réglage commun et refuser un doublon sans modifier la règle présente."""
    validate_care_type(database, payload.care_type_id)
    # Le verrou du responsable sérialise les réglages communs concurrents.
    database.scalar(select(User.id).where(User.id == user.id).with_for_update())
    # La règle appartient au compte et survit à la suppression des chevaux.
    # FOR KEY SHARE maintient au moins un cheval jusqu'à sa création sans
    # changer sa révision. Si le dernier est déjà supprimé, conserver le 422.
    existing_horse = database.scalar(
        select(Horse.id)
        .where(Horse.owner_id == user.id)
        .limit(1)
        .with_for_update(read=True, key_share=True)
    )
    if existing_horse is None:
        raise HTTPException(
            422,
            detail={
                "code": "validation_error",
                "message": "Ajoutez un cheval avant de configurer ses rappels.",
                "fields": ["horse_id"],
            },
        )
    rule = database.scalar(
        select(GeneralCareReminder)
        .where(
            GeneralCareReminder.owner_id == user.id,
            GeneralCareReminder.care_type_id == payload.care_type_id,
        )
        .with_for_update()
    )
    if rule is not None:
        raise auth_error(
            409,
            "general_reminder_already_configured",
            "Un rappel automatique général existe déjà pour ce type de soin. "
            "Ouvrez les réglages généraux des rappels pour le modifier.",
        )
    ensure_demo_capacity(database, settings, user.id, "reminders")
    now = now_utc()
    with reminder_write(database):
        rule = database.scalars(
            insert(GeneralCareReminder)
            .values(owner_id=user.id, created_at=now, updated_at=now, **payload.model_dump())
            .returning(GeneralCareReminder)
        ).one()
        # Calculer les échéances tant que le cheval nécessaire à la création existe.
        result = general_result(database, rule, user.id)
    return result


@router.put("/care-reminders/general/{reminder_id}", response_model=GeneralReminderResult)
def update_general_reminder(
    reminder_id: UUID,
    payload: GeneralReminderUpdateInput,
    database: Database,
    csrf: CsrfSession,
    user: DemoWriter,
) -> GeneralReminderResult:
    """Modifier la fréquence de la règle générale à la révision attendue."""
    owner_id = user.id
    # Garder le même ordre de verrouillage que la création d'une règle générale.
    database.scalar(select(User.id).where(User.id == owner_id).with_for_update())
    with reminder_write(database):
        rule = update_owned_general_reminder(database, reminder_id, owner_id, payload)
        result = general_result(database, rule, owner_id)
    return result


def general_result(
    database: Session, rule: GeneralCareReminder, owner_id: UUID
) -> GeneralReminderResult:
    """Construire la réponse avec la fréquence courante et les échéances effectives."""
    return GeneralReminderResult(
        rule=GeneralReminderView.model_validate(rule),
        reminders=[
            item
            for item in effective_reminders(database, owner_id, care_type_id=rule.care_type_id)
            if item.automatic
        ],
    )


def individual_view(database: Session, reminder: CareReminder, owner_id: UUID) -> ReminderView:
    """Préciser la règle de repli sans changer la priorité du réglage individuel."""
    general_id = (
        database.scalar(
            select(GeneralCareReminder.id).where(
                GeneralCareReminder.owner_id == owner_id,
                GeneralCareReminder.care_type_id == reminder.care_type_id,
            )
        )
        if reminder.automatic
        else None
    )
    return reminder_view(
        reminder, latest_care_date(database, reminder.horse_id, reminder.care_type_id), general_id
    )


@router.post("/horses/{horse_id}/care-reminders", response_model=ReminderView, status_code=201)
def create_reminder(
    horse_id: UUID,
    payload: ReminderInput,
    response: Response,
    database: Database,
    csrf: CsrfSession,
    user: DemoWriter,
    settings: AuthSettings,
) -> ReminderView:
    """Enregistrer les paramètres, même sans premier soin, sans intervention fictive."""
    reserve_horse_for_addition(database, horse_id, user.id)
    validate_care_type(database, payload.care_type_id)
    if payload.automatic:
        # La fiche est déjà verrouillée. Une création concurrente pour le
        # même cheval verra le premier réglage avant de vérifier ce doublon.
        check_automatic_conflict(database, horse_id, payload.care_type_id)
    ensure_demo_capacity(database, settings, user.id, "reminders")
    now = now_utc()
    with reminder_write(database):
        reminder = database.scalars(
            insert(CareReminder)
            .values(horse_id=horse_id, created_at=now, updated_at=now, **payload.model_dump())
            .returning(CareReminder)
        ).one()
        # Construire aussi l'échéance et la règle de repli avant de libérer
        # le cheval. Le gestionnaire ne sort normalement qu'après le commit.
        result = individual_view(database, reminder, user.id)
    response.headers["Location"] = f"/horses/{horse_id}/care-reminders/{result.id}"
    return result


@router.get("/horses/{horse_id}/care-reminders/{reminder_id}", response_model=ReminderView)
def read_reminder(
    horse_id: UUID, reminder_id: UUID, database: Database, user: AcceptedUser
) -> ReminderView:
    """Vérifier ensemble les deux identifiants et le responsable, avant toute restitution."""
    reminder = owned_reminder(database, horse_id, reminder_id, user.id)
    return individual_view(database, reminder, user.id)


@router.put("/horses/{horse_id}/care-reminders/{reminder_id}", response_model=ReminderView)
def update_reminder(
    horse_id: UUID,
    reminder_id: UUID,
    payload: ReminderUpdateInput,
    database: Database,
    csrf: CsrfSession,
    user: DemoWriter,
) -> ReminderView:
    """Modifier le rappel individuel si sa révision correspond encore."""
    owner_id = user.id
    with reminder_write(database):
        reminder = update_owned_reminder(database, horse_id, reminder_id, owner_id, payload)
        # La réponse reflète les champs de cette sauvegarde avant de libérer la ligne.
        result = individual_view(database, reminder, owner_id)
    return result


@router.delete("/horses/{horse_id}/care-reminders/{reminder_id}", status_code=204)
def delete_reminder(
    horse_id: UUID,
    reminder_id: UUID,
    revision: DeleteRevision,
    database: Database,
    csrf: CsrfSession,
    user: DemoWriter,
) -> Response:
    """Désactiver la révision confirmée du rappel individuel de ce cheval."""
    delete_owned_reminder(database, horse_id, reminder_id, user.id, revision)
    database.commit()
    return Response(status_code=204)
