"""Borner les écritures et le stockage du carnet partagé de démonstration.

Le verrou de restauration est conservé jusqu'au commit de la route : deux
créations ou remplacements de photo ne peuvent pas consommer la même place.
Les compteurs de fréquence ont leur propre transaction et survivent aux refus.

La limite de quantité et la limite de fréquence sont complémentaires : la première
protège le carnet stocké, la seconde borne les actions successives. Remplacer une photo
déduit ses anciens octets avant de comparer le nouveau volume au plafond.
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crin_serein.auth.dependencies import AcceptedUser, AuthSettings, CsrfSession, Database
from crin_serein.auth.models import User
from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error, rate_allowed
from crin_serein.care.models import CareEvent
from crin_serein.core.config import Settings
from crin_serein.db.session import get_rate_limit_engine
from crin_serein.demo.models import DemoState
from crin_serein.horses.models import Horse
from crin_serein.reminders.models import CareReminder, GeneralCareReminder


def lock_demo_data(database: Session) -> None:
    """Sérialiser les écritures avec la restauration quotidienne sur PostgreSQL."""
    state = database.scalar(select(DemoState).where(DemoState.id == 1).with_for_update())
    if state is None:
        raise auth_error(
            503, "demo_unavailable", "La démonstration est momentanément indisponible."
        )


def require_demo_writer(
    request: Request,
    database: Database,
    settings: AuthSettings,
    csrf: CsrfSession,
    user: AcceptedUser,
) -> User:
    """Limiter les écritures métier après identification et vérification du CSRF.

    L'adresse vient du serveur ou du relais authentifié, jamais d'un en-tête lu
    ici. Une nouvelle session ne remet pas ce compteur à zéro. Les GET et les
    parcours de connexion conservent leurs contrôles propres.
    """
    if settings.demo_mode:
        address = request.client.host if request.client else "unknown"
        if not rate_allowed(
            get_rate_limit_engine(request),
            "demo:write:ip",
            address,
            settings.demo_write_limit,
            settings.demo_write_window_seconds,
            now_utc(),
        ):
            raise auth_error(
                429,
                "demo_write_limited",
                "Trop de modifications dans la démonstration. Patientez avant de réessayer.",
                settings.demo_write_window_seconds,
            )
        lock_demo_data(database)
    return user


# Toutes les routes d'écriture du carnet emploient cette dépendance, y compris
# les suppressions et les règles générales ; les lectures gardent AcceptedUser.
DemoWriter = Annotated[User, Depends(require_demo_writer)]


def ensure_demo_capacity(
    database: Session,
    settings: Settings,
    owner_id: UUID,
    resource: Literal["horses", "care", "reminders"],
) -> None:
    """Refuser un ajout au plafond sans empêcher les corrections ou suppressions."""
    if not settings.demo_mode:
        return
    if resource == "horses":
        used = database.scalar(select(func.count(Horse.id)).where(Horse.owner_id == owner_id)) or 0
        maximum = settings.demo_max_horses
        code, label = "demo_horse_limit", "chevaux"
    elif resource == "care":
        used = (
            database.scalar(
                select(func.count(CareEvent.id))
                .join(Horse, Horse.id == CareEvent.horse_id)
                .where(Horse.owner_id == owner_id)
            )
            or 0
        )
        maximum = settings.demo_max_care_events
        code, label = "demo_care_limit", "soins"
    else:
        # Compter les lignes réellement stockées : rappels ponctuels, exceptions
        # automatiques et règles générales, sans multiplier leurs dates héritées.
        used = (
            database.scalar(
                select(func.count(CareReminder.id))
                .join(Horse, Horse.id == CareReminder.horse_id)
                .where(Horse.owner_id == owner_id)
            )
            or 0
        ) + (
            database.scalar(
                select(func.count(GeneralCareReminder.id)).where(
                    GeneralCareReminder.owner_id == owner_id
                )
            )
            or 0
        )
        maximum = settings.demo_max_reminders
        code, label = "demo_reminder_limit", "rappels"
    if used >= maximum:
        raise auth_error(
            409,
            code,
            f"La limite de {label} du carnet partagé est atteinte. "
            "Supprimez un élément ou réessayez après la remise à zéro quotidienne.",
        )


def ensure_demo_photo_capacity(
    database: Session,
    settings: Settings,
    owner_id: UUID,
    photo: bytes | None,
    horse_id: UUID | None = None,
) -> None:
    """Compter les octets stockés, en déduisant la photo remplacée sans charger les autres."""
    if not settings.demo_mode or photo is None:
        return
    statement = select(func.sum(func.length(Horse.photo_data))).where(Horse.owner_id == owner_id)
    if horse_id is not None:
        statement = statement.where(Horse.id != horse_id)
    used = database.scalar(statement) or 0
    if used + len(photo) > settings.demo_max_photo_bytes:
        raise auth_error(
            409,
            "demo_photo_limit",
            "Le stockage des photos de la démonstration est plein. "
            "Retirez une photo ou réessayez après la remise à zéro quotidienne.",
        )
