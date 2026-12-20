"""Calculer les rappels calendaires depuis les seuls soins réalisés correspondants.

Les mois et années gardent le jour lorsque possible, sinon le dernier jour du mois.
Le calcul à la lecture suit les ajouts, corrections et suppressions sans stocker de
date périmée. Aucune fréquence médicale n'est déduite du type de soin.

Le dernier soin est choisi par sa date d'intervention, indépendamment de son ordre de
saisie. Sans intervention de départ, une règle reste configurée mais sans échéance ; un
dépassement de l'année maximale est signalé séparément d'une attente normale.
"""

from calendar import monthrange
from datetime import date, timedelta
from typing import cast
from uuid import UUID, uuid4, uuid5

from fastapi import HTTPException
from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.orm import Session

from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error
from crin_serein.care.models import CareEvent
from crin_serein.care.services import validate_care_type
from crin_serein.horses.models import Horse
from crin_serein.horses.services import horse_belongs_to
from crin_serein.reminders.models import CareReminder, GeneralCareReminder
from crin_serein.reminders.schemas import (
    FrequencyUnit,
    GeneralReminderUpdateInput,
    ReminderSchedule,
    ReminderUpdateInput,
    ReminderView,
)


def next_care_date(last_date: date, interval: int, unit: FrequencyUnit) -> date:
    """Ajouter une durée calendaire, en traitant notamment le 29 février et le 31 janvier."""
    if unit in ("days", "weeks"):
        return last_date + timedelta(days=interval * (7 if unit == "weeks" else 1))
    month_index = (last_date.year - 1) * 12 + last_date.month - 1
    month_index += interval * (12 if unit == "years" else 1)
    year, month = month_index // 12 + 1, month_index % 12 + 1
    if year > 9999:
        raise OverflowError("Date hors du calendrier")
    return date(year, month, min(last_date.day, monthrange(year, month)[1]))


def automatic_schedule(
    last_date: date | None, interval: int, unit: FrequencyUnit
) -> ReminderSchedule:
    """Permettre un réglage avant le premier soin, sans lui inventer une date de départ."""
    if last_date is None:
        return ReminderSchedule(last_care_date=None, due_date=None)
    try:
        due_date = next_care_date(last_date, interval, unit)
    except OverflowError:
        return ReminderSchedule(
            last_care_date=last_date, due_date=None, calculation_error="date_out_of_range"
        )
    return ReminderSchedule(last_care_date=last_date, due_date=due_date)


def latest_care_date(database: Session, horse_id: UUID, type_id: UUID) -> date | None:
    """Utiliser la date d'intervention maximale, indépendamment de l'ordre de saisie."""
    return database.scalar(
        select(func.max(CareEvent.care_date)).where(
            CareEvent.horse_id == horse_id, CareEvent.care_type_id == type_id
        )
    )


def reminder_view(
    reminder: CareReminder, last_date: date | None, general_id: UUID | None = None
) -> ReminderView:
    """Assembler le contrat public à partir de la règle et de son dernier soin."""
    schedule = (
        automatic_schedule(
            last_date, reminder.frequency_interval, cast(FrequencyUnit, reminder.frequency_unit)
        )
        if reminder.automatic
        and reminder.frequency_interval is not None
        and reminder.frequency_unit in ("days", "weeks", "months", "years")
        else ReminderSchedule(last_care_date=None, due_date=reminder.due_date)
    )
    return ReminderView(
        id=reminder.id,
        horse_id=reminder.horse_id,
        care_type_id=reminder.care_type_id,
        automatic=reminder.automatic,
        frequency_interval=reminder.frequency_interval,
        frequency_unit=cast(FrequencyUnit | None, reminder.frequency_unit),
        created_at=reminder.created_at,
        updated_at=reminder.updated_at,
        revision=reminder.revision,
        source="specific" if reminder.automatic else "punctual",
        general_reminder_id=general_id if reminder.automatic else None,
        **schedule.model_dump(),
    )


def inherited_view(
    rule: GeneralCareReminder, horse_id: UUID, last_date: date | None
) -> ReminderView:
    """Donner une identité stable à l'échéance héritée sans dupliquer le réglage commun."""
    return ReminderView(
        id=uuid5(rule.id, str(horse_id)),
        horse_id=horse_id,
        care_type_id=rule.care_type_id,
        automatic=True,
        frequency_interval=rule.frequency_interval,
        frequency_unit=cast(FrequencyUnit, rule.frequency_unit),
        created_at=rule.created_at,
        updated_at=rule.updated_at,
        revision=rule.revision,
        source="general",
        general_reminder_id=rule.id,
        **automatic_schedule(
            last_date, rule.frequency_interval, cast(FrequencyUnit, rule.frequency_unit)
        ).model_dump(),
    )


def effective_reminders(
    database: Session,
    owner_id: UUID,
    horse_id: UUID | None = None,
    care_type_id: UUID | None = None,
) -> list[ReminderView]:
    """Appliquer la priorité spécifique puis générale, sans cacher les dates ponctuelles."""
    general = select(GeneralCareReminder).where(GeneralCareReminder.owner_id == owner_id)
    if care_type_id is not None:
        general = general.where(GeneralCareReminder.care_type_id == care_type_id)
    rules = {rule.care_type_id: rule for rule in database.scalars(general)}
    individual = (
        select(CareReminder, func.max(CareEvent.care_date))
        .join(Horse, Horse.id == CareReminder.horse_id)
        .outerjoin(
            CareEvent,
            and_(
                CareEvent.horse_id == CareReminder.horse_id,
                CareEvent.care_type_id == CareReminder.care_type_id,
            ),
        )
        .where(Horse.owner_id == owner_id)
        .group_by(CareReminder.id)
    )
    if horse_id is not None:
        individual = individual.where(Horse.id == horse_id)
    if care_type_id is not None:
        individual = individual.where(CareReminder.care_type_id == care_type_id)
    views = []
    overrides = set()
    for reminder, last_date in database.execute(individual):
        rule = rules.get(reminder.care_type_id)
        views.append(reminder_view(reminder, last_date, rule.id if rule else None))
        if reminder.automatic:
            overrides.add((reminder.horse_id, reminder.care_type_id))
    inherited = (
        select(Horse.id, GeneralCareReminder, func.max(CareEvent.care_date))
        .join(GeneralCareReminder, GeneralCareReminder.owner_id == Horse.owner_id)
        .outerjoin(
            CareEvent,
            and_(
                CareEvent.horse_id == Horse.id,
                CareEvent.care_type_id == GeneralCareReminder.care_type_id,
            ),
        )
        .where(Horse.owner_id == owner_id)
        .group_by(Horse.id, GeneralCareReminder.id)
    )
    if horse_id is not None:
        inherited = inherited.where(Horse.id == horse_id)
    if care_type_id is not None:
        inherited = inherited.where(GeneralCareReminder.care_type_id == care_type_id)
    for identity, rule, last_date in database.execute(inherited):
        if (identity, rule.care_type_id) not in overrides:
            views.append(inherited_view(rule, identity, last_date))
    return sorted(
        views,
        key=lambda item: (
            item.due_date is None,
            item.due_date or date.max,
            item.created_at,
            item.id,
        ),
    )


def owned_general_reminder(
    database: Session, reminder_id: UUID, owner_id: UUID
) -> GeneralCareReminder:
    """Masquer de la même manière un réglage commun absent ou appartenant à un autre compte."""
    reminder = database.scalar(
        select(GeneralCareReminder).where(
            GeneralCareReminder.id == reminder_id,
            GeneralCareReminder.owner_id == owner_id,
        )
    )
    if reminder is None:
        raise auth_error(404, "reminder_not_found", "Ce rappel est introuvable ou inaccessible.")
    return reminder


def owned_reminder(
    database: Session, horse_id: UUID, reminder_id: UUID, owner_id: UUID
) -> CareReminder:
    """Masquer de la même manière une identité absente ou appartenant à un autre compte."""
    reminder = database.scalar(
        select(CareReminder)
        .join(Horse, Horse.id == CareReminder.horse_id)
        .where(CareReminder.id == reminder_id, Horse.id == horse_id, Horse.owner_id == owner_id)
    )
    if reminder is None:
        raise auth_error(404, "reminder_not_found", "Ce rappel est introuvable ou inaccessible.")
    return reminder


def check_automatic_conflict(
    database: Session, horse_id: UUID, care_type_id: UUID, reminder_id: UUID | None = None
) -> None:
    """Guider la modification d'une règle existante plutôt que créer deux rappels concurrents."""
    query = select(CareReminder.id).where(
        CareReminder.horse_id == horse_id,
        CareReminder.care_type_id == care_type_id,
        CareReminder.automatic.is_(True),
    )
    if reminder_id is not None:
        query = query.where(CareReminder.id != reminder_id)
    if database.scalar(query) is not None:
        raise auth_error(
            409,
            "reminder_already_configured",
            "Un rappel automatique existe déjà pour ce cheval et ce type de soin. "
            "Ouvrez-le dans la liste des rappels pour le modifier.",
        )


def reminder_revision_conflict() -> HTTPException:
    """Inviter le responsable à relire le réglage avant de le modifier ou de le désactiver."""
    return auth_error(
        409,
        "reminder_revision_conflict",
        "Ce rappel a été modifié depuis sa lecture. Rechargez-le avant de continuer.",
    )


def update_owned_reminder(
    database: Session,
    horse_id: UUID,
    reminder_id: UUID,
    owner_id: UUID,
    payload: ReminderUpdateInput,
) -> CareReminder:
    """Confirmer une modification individuelle liée au cheval et à la révision lue."""
    if owned_reminder(database, horse_id, reminder_id, owner_id).revision != payload.revision:
        raise reminder_revision_conflict()
    validate_care_type(database, payload.care_type_id)
    if payload.automatic:
        check_automatic_conflict(database, horse_id, payload.care_type_id, reminder_id)
    owner = horse_belongs_to(horse_id, owner_id)
    saved = database.scalars(
        update(CareReminder)
        .where(CareReminder.id == reminder_id, CareReminder.horse_id == horse_id, owner)
        .where(CareReminder.revision == payload.revision)
        .values(**payload.model_dump(exclude={"revision"}), revision=uuid4(), updated_at=now_utc())
        .returning(CareReminder)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if saved is None:
        owned_reminder(database, horse_id, reminder_id, owner_id)
        raise reminder_revision_conflict()
    return saved


def update_owned_general_reminder(
    database: Session, reminder_id: UUID, owner_id: UUID, payload: GeneralReminderUpdateInput
) -> GeneralCareReminder:
    """Remplacer la fréquence d'une règle générale à la révision attendue."""
    rule = owned_general_reminder(database, reminder_id, owner_id)
    if rule.revision != payload.revision:
        raise reminder_revision_conflict()
    if payload.care_type_id != rule.care_type_id:
        raise HTTPException(
            422,
            detail={
                "code": "validation_error",
                "message": "Le type de soin de ce rappel général ne peut pas être modifié.",
                "fields": ["care_type_id"],
            },
        )
    saved = database.scalars(
        update(GeneralCareReminder)
        .where(GeneralCareReminder.id == reminder_id, GeneralCareReminder.owner_id == owner_id)
        .where(GeneralCareReminder.revision == payload.revision)
        .values(
            frequency_interval=payload.frequency_interval,
            frequency_unit=payload.frequency_unit,
            revision=uuid4(),
            updated_at=now_utc(),
        )
        .returning(GeneralCareReminder)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if saved is None:
        owned_general_reminder(database, reminder_id, owner_id)
        raise reminder_revision_conflict()
    return saved


def delete_owned_reminder(
    database: Session, horse_id: UUID, reminder_id: UUID, owner_id: UUID, revision: UUID
) -> None:
    """Désactiver uniquement le réglage individuel présenté au responsable.

    La date calculée peut évoluer après un soin. Seule la révision du réglage
    détermine si sa désactivation et le retour éventuel à la règle générale
    correspondent encore à la confirmation.
    """
    removed = database.scalar(
        delete(CareReminder)
        .where(CareReminder.id == reminder_id, CareReminder.horse_id == horse_id)
        .where(horse_belongs_to(horse_id, owner_id), CareReminder.revision == revision)
        .returning(CareReminder.id)
    )
    if removed is None:
        owned_reminder(database, horse_id, reminder_id, owner_id)
        raise reminder_revision_conflict()


def delete_owned_general_reminder(
    database: Session, reminder_id: UUID, owner_id: UUID, revision: UUID
) -> None:
    """Retirer la règle commune par son identité et sa révision dans une seule écriture.

    Filtrer par l'identifiant protège aussi une règle recréée pour le même type
    de soin. Les occurrences héritées sont calculées à la lecture, les exceptions
    individuelles sont stockées séparément.
    """
    removed = database.scalar(
        delete(GeneralCareReminder)
        .where(GeneralCareReminder.id == reminder_id, GeneralCareReminder.owner_id == owner_id)
        .where(GeneralCareReminder.revision == revision)
        .returning(GeneralCareReminder.id)
    )
    if removed is None:
        owned_general_reminder(database, reminder_id, owner_id)
        raise reminder_revision_conflict()
