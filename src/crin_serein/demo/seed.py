"""Créer et restaurer le seul carnet partagé de la démo, sans toucher à une base réelle.

Les identités déterministes permettent de retrouver les objets fictifs entre deux
restaurations. Le changement de jour est évalué en Europe/Paris ; la remise à zéro et
les écritures du carnet se coordonnent avec le même verrou de démonstration.
"""

import asyncio
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import Engine, delete, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.security import as_utc, hash_password, now_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.core.config import Settings
from crin_serein.demo.access import DEMO_EMAIL, DEMO_PASSWORD
from crin_serein.demo.models import DemoState
from crin_serein.horses.models import Horse
from crin_serein.reminders.models import CareReminder, GeneralCareReminder
from crin_serein.terms.models import TermsRegistry, TermsVersion

logger = logging.getLogger(__name__)
PARIS = ZoneInfo("Europe/Paris")
DEMO_USER_ID = uuid5(NAMESPACE_URL, "crin-serein:demo:user")
DEMO_TERMS_ID = uuid5(NAMESPACE_URL, "crin-serein:demo:terms")
DEMO_TERMS_CONTENT = (
    "Démonstration Crin Serein — données fictives.\n\n"
    "Cet espace partagé permet de découvrir le carnet des chevaux, les soins, les dépenses "
    "et les rappels. Les modifications sont visibles par les autres visiteurs et sont "
    "effacées chaque jour. Ne saisissez aucune information personnelle ou réelle.\n\n"
    "Les inscriptions, les emails et la gestion des identifiants sont désactivés. "
    "Ce texte de démonstration ne constitue pas les CGU du futur service."
)


def seed_demo(
    engine: Engine, settings: Settings, *, force: bool = False, now: datetime | None = None
) -> bool:
    """Restaurer atomiquement après minuit à Paris ; refuser toute base non réservée à la démo.

    L'UUID réservé protège aussi contre un compte réel portant l'adresse de démo.
    Le verrou SQL évite deux restaurations concurrentes. Un redémarrage le même
    jour conserve les essais ; seules les données du compte fictif sont remplacées.
    """
    if not settings.demo_mode:
        raise ValueError("La restauration exige DEMO_MODE=true sur une base dédiée")
    instant = now or now_utc()
    today = instant.astimezone(PARIS).date()
    with Session(engine) as database, database.begin():
        insert = postgres_insert if engine.dialect.name == "postgresql" else sqlite_insert
        inserted = database.execute(
            insert(DemoState)
            .values(id=1, reset_at=instant)
            .on_conflict_do_nothing(index_elements=[DemoState.id])
            .returning(DemoState.id)
        ).scalar_one_or_none()
        state = database.scalar(select(DemoState).where(DemoState.id == 1).with_for_update())
        assert state is not None
        if database.scalar(select(User.id).where(User.id != DEMO_USER_ID).limit(1)) is not None:
            raise ValueError("La base contient des comptes étrangers à la démonstration")
        if (
            database.scalar(
                select(TermsVersion.id).where(TermsVersion.id != DEMO_TERMS_ID).limit(1)
            )
            is not None
        ):
            raise ValueError("La base contient des textes étrangers à la démonstration")
        user = database.get(User, DEMO_USER_ID)
        if user is not None and (user.email != DEMO_EMAIL or user.role != "user"):
            raise ValueError("L'identité réservée à la démonstration a été modifiée")
        if (
            inserted is None
            and not force
            and user is not None
            and (as_utc(state.reset_at).astimezone(PARIS).date() == today)
        ):
            return False
        types = {item.code: item.id for item in database.scalars(select(CareType))}
        if (
            not {
                "marechal",
                "vaccin",
                "dentiste",
                "osteo",
                "vermifuge",
                "veterinaire",
                "cure",
                "autre",
            }
            <= types.keys()
        ):
            raise ValueError("Appliquez les migrations du catalogue avant de préparer la démo")
        if user is None:
            user = User(
                id=DEMO_USER_ID,
                email=DEMO_EMAIL,
                display_name="Camille (démo)",
                role="user",
                password_hash=hash_password(DEMO_PASSWORD),
                is_active=True,
                email_verified_at=instant,
                created_at=instant,
            )
            database.add(user)
            database.flush()
        # Le texte est fictif et ne demande pas de fausse acceptation personnelle.
        if database.get(TermsVersion, DEMO_TERMS_ID) is None:
            registry = database.get(TermsRegistry, 1)
            if registry is None:
                registry = TermsRegistry(id=1, publication_count=0)
                database.add(registry)
            registry.publication_count = 1
            database.add(
                TermsVersion(
                    id=DEMO_TERMS_ID,
                    version="demo-1",
                    content=DEMO_TERMS_CONTENT,
                    change_summary="Présentation de l'espace de démonstration.",
                    requires_acceptance=False,
                    revision=1,
                    created_at=instant,
                    updated_at=instant,
                    published_at=instant,
                    publication_number=1,
                )
            )
        # Les suppressions explicites gardent les mêmes garanties sur SQLite sans
        # dépendre de ses réglages de FK ; PostgreSQL impose aussi les cascades.
        horse_ids = select(Horse.id).where(Horse.owner_id == DEMO_USER_ID)
        database.execute(delete(CareEvent).where(CareEvent.horse_id.in_(horse_ids)))
        database.execute(delete(CareReminder).where(CareReminder.horse_id.in_(horse_ids)))
        database.execute(delete(Horse).where(Horse.owner_id == DEMO_USER_ID))
        database.execute(
            delete(GeneralCareReminder).where(GeneralCareReminder.owner_id == DEMO_USER_ID)
        )
        horses = []
        for name, year, sex, breed in (
            ("Aurore", 2015, "mare", "Selle français"),
            ("Nimbus", 2018, "gelding", "Connemara"),
            ("Praline", 2012, "mare", "Haflinger"),
        ):
            horse = Horse(
                owner_id=DEMO_USER_ID,
                name=name,
                birth_year=year,
                sex=sex,
                breed=breed,
                notes="Cheval fictif du carnet de démonstration.",
                created_at=instant,
                updated_at=instant,
            )
            database.add(horse)
            horses.append(horse)
        database.flush()
        # Douze mois glissants rendent le graphique utile quelle que soit la date.
        for offset in range(12):
            month_index = today.year * 12 + today.month - 1 - offset
            year, month = divmod(month_index, 12)
            day = date(year, month + 1, min(today.day, 10))
            for index, horse in enumerate(horses):
                code = ("marechal", "osteo", "dentiste", "vaccin")[offset % 4]
                database.add(
                    CareEvent(
                        horse_id=horse.id,
                        care_type_id=types[code],
                        care_date=day,
                        professional="Équipe des Prés (fictive)",
                        notes="Intervention fictive pour découvrir l'historique et les dépenses.",
                        price=Decimal(55 + index * 15 + offset * 3),
                        created_at=instant,
                        updated_at=instant,
                    )
                )
        for index, code in enumerate(("vermifuge", "veterinaire", "cure", "autre")):
            day = today - timedelta(days=index + 2)
            database.add(
                CareEvent(
                    horse_id=horses[index % 3].id,
                    care_type_id=types[code],
                    care_date=day,
                    end_date=day + timedelta(days=5) if code == "cure" else None,
                    product="Complément fictif" if code == "cure" else None,
                    price=None if code == "autre" else Decimal(index * 24),
                    created_at=instant,
                    updated_at=instant,
                )
            )
        for index, days in enumerate((-3, 0, 7, 16, 28)):
            database.add(
                CareReminder(
                    horse_id=horses[index % 3].id,
                    care_type_id=types["dentiste"],
                    automatic=False,
                    due_date=today + timedelta(days=days),
                    created_at=instant,
                    updated_at=instant,
                )
            )
        database.add(
            GeneralCareReminder(
                owner_id=DEMO_USER_ID,
                care_type_id=types["vaccin"],
                frequency_interval=1,
                frequency_unit="years",
                created_at=instant,
                updated_at=instant,
            )
        )
        database.add(
            CareReminder(
                horse_id=horses[0].id,
                care_type_id=types["marechal"],
                automatic=True,
                frequency_interval=6,
                frequency_unit="weeks",
                created_at=instant,
                updated_at=instant,
            )
        )
        state.reset_at = instant
    return True


async def demo_loop(engine: Engine, settings: Settings, stopped: asyncio.Event) -> None:
    """Vérifier le jour chaque minute, avec reprise après une indisponibilité SQL."""
    while not stopped.is_set():
        try:
            await asyncio.wait_for(stopped.wait(), timeout=60)
        except TimeoutError:
            try:
                await asyncio.to_thread(seed_demo, engine, settings)
            except (SQLAlchemyError, ValueError, HTTPException):
                # Une place Argon2 occupée reporte aussi la restauration : la
                # tâche périodique doit rester vivante pour le prochain passage.
                logger.error("La restauration de démonstration a échoué ; nouvel essai à venir.")
