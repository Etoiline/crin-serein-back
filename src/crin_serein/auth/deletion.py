"""Fermer immédiatement les accès puis reprendre les notifications et la purge en base.

Le traitement n'utilise pas de minuteur par compte : les échéances persistent
dans PostgreSQL. Les verrous coordonnent plusieurs workers et l'annulation admin.
Une panne de remise du rappel reporte la purge pour laisser au moins 24 heures.

Les durées de fermeture, de préavis et de conservation du registre d'effacement
répondent à trois usages distincts. L'effacement cible le compte et ses références
privées tout en conservant les catalogues et textes partagés par les autres
utilisateurs.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, and_, delete, or_, select, update
from sqlalchemy.orm import Session

from crin_serein.auth.email_templates import EmailContent
from crin_serein.auth.emails import EmailSender
from crin_serein.auth.models import (
    AccountErasure,
    AccountToken,
    AuthRateLimit,
    AuthSession,
    EmailChangeRequest,
    User,
)
from crin_serein.auth.security import as_utc, now_utc
from crin_serein.care.models import CareEvent
from crin_serein.core.config import Settings
from crin_serein.horses.models import Horse
from crin_serein.reminders.models import CareReminder, GeneralCareReminder
from crin_serein.terms.models import TermsAcceptance

logger = logging.getLogger(__name__)
DELETION_DELAY = timedelta(days=7)
REMINDER_DELAY = timedelta(hours=24)
ERASURE_RETENTION = timedelta(days=30)


def deletion_email(user: User, settings: Settings, *, reminder: bool = False) -> EmailContent:
    """Annoncer l'échéance en heure de Paris et le contact surveillé pour l'annulation."""
    assert user.deletion_scheduled_at is not None
    deadline = as_utc(user.deletion_scheduled_at).astimezone(ZoneInfo("Europe/Paris"))
    text_date = deadline.strftime("%d/%m/%Y à %H:%M %Z")
    return EmailContent(
        subject=(
            "Rappel : suppression de votre compte Crin Serein"
            if reminder
            else "Suppression de votre compte Crin Serein programmée"
        ),
        heading="Votre compte sera supprimé définitivement.",
        preview=f"Suppression programmée à partir du {text_date}.",
        reply_to=settings.account_support_email,
        paragraphs=(
            "Vos accès sont désactivés et toutes vos sessions sont fermées.",
            f"Votre compte, vos chevaux, leurs soins, prix, notes et rappels "
            f"seront effacés à partir du {text_date}.",
            f"Pour annuler avant cette échéance, écrivez à {settings.account_support_email} "
            "depuis l'adresse de ce compte. Ne communiquez jamais votre mot de passe.",
        ),
        notice=(
            "Ce rappel vous laisse au moins 24 heures après sa remise au service email. "
            "Une panne peut décaler exceptionnellement l'effacement."
            if reminder
            else "Une nouvelle connexion n'annule pas la suppression. "
            "L'annulation est traitée par le support après vérification."
        ),
    )


def erase_account(database: Session, user_id: UUID) -> None:
    """Effacer uniquement le carnet ciblé ; conserver les catalogues et textes communs.

    Les DELETE explicites rendent aussi le contrat vérifiable sur SQLite sans
    dépendre de l'activation des cascades. RESTRICT reste en place sur le cheval.
    Le compte doit être verrouillé par l'appelant et le commit reste son choix.
    """
    horses = select(Horse.id).where(Horse.owner_id == user_id)
    database.execute(delete(CareEvent).where(CareEvent.horse_id.in_(horses)))
    database.execute(delete(CareReminder).where(CareReminder.horse_id.in_(horses)))
    database.execute(delete(Horse).where(Horse.owner_id == user_id))
    database.execute(delete(GeneralCareReminder).where(GeneralCareReminder.owner_id == user_id))
    for model in (AuthSession, AccountToken, EmailChangeRequest, TermsAcceptance):
        database.execute(delete(model).where(model.user_id == user_id))
    database.execute(delete(User).where(User.id == user_id))


def process_account_deletions(
    engine: Engine, settings: Settings, sender: EmailSender, now: datetime | None = None
) -> int:
    """Reprendre au plus cent comptes, sans doubler les envois entre workers vivants.

    Une remise SMTP réussie puis un crash avant commit peut répéter un email :
    SMTP n'offre pas de remise exactement une fois. Un échec n'efface aucune donnée.
    La purge exige un rappel remis depuis 24 heures et une échéance atteinte.
    """
    instant = as_utc(now or now_utc())
    processed = 0
    with Session(engine) as database:
        ids = list(
            database.scalars(
                select(User.id)
                .where(
                    User.deletion_requested_at.is_not(None),
                    or_(User.deletion_retry_at.is_(None), User.deletion_retry_at <= instant),
                    or_(
                        User.deletion_notice_sent_at.is_(None),
                        and_(
                            User.deletion_reminder_sent_at.is_(None),
                            User.deletion_scheduled_at <= instant + REMINDER_DELAY,
                        ),
                        and_(
                            User.deletion_reminder_sent_at <= instant - REMINDER_DELAY,
                            User.deletion_scheduled_at <= instant,
                        ),
                    ),
                )
                .order_by(User.deletion_scheduled_at, User.id)
                # Un compte déjà averti qui attend encore sa purge ne doit pas
                # occuper les cent places au détriment d'une notification due.
                .limit(100)
            )
        )
    for user_id in ids:
        try:
            with Session(engine) as database:
                user = database.scalar(
                    select(User)
                    .where(User.id == user_id, User.deletion_requested_at.is_not(None))
                    .with_for_update(skip_locked=True)
                )
                if user is None:
                    continue
                if user.deletion_retry_at is not None and as_utc(user.deletion_retry_at) > instant:
                    continue
                if user.is_active:
                    # La contrainte SQL refuse cet état ; garder aussi un garde métier.
                    continue
                assert user.deletion_scheduled_at is not None
                if user.deletion_notice_sent_at is None:
                    sender.send(user.email, deletion_email(user, settings))
                    user.deletion_notice_sent_at = instant
                if (
                    user.deletion_reminder_sent_at is None
                    and as_utc(user.deletion_scheduled_at) - REMINDER_DELAY <= instant
                ):
                    # La minute de marge couvre la remise SMTP bornée à dix secondes.
                    # L'email annonce la nouvelle date lorsque le rappel a pris du retard.
                    user.deletion_scheduled_at = max(
                        as_utc(user.deletion_scheduled_at),
                        instant + REMINDER_DELAY + timedelta(minutes=1),
                    )
                    sender.send(user.email, deletion_email(user, settings, reminder=True))
                    user.deletion_reminder_sent_at = max(instant, now_utc())
                    user.deletion_scheduled_at = max(
                        as_utc(user.deletion_scheduled_at),
                        as_utc(user.deletion_reminder_sent_at) + REMINDER_DELAY,
                    )
                if (
                    user.deletion_reminder_sent_at is not None
                    and as_utc(user.deletion_scheduled_at) <= instant
                    and as_utc(user.deletion_reminder_sent_at) + REMINDER_DELAY <= instant
                ):
                    erase_account(database, user.id)
                    database.merge(
                        AccountErasure(
                            user_id=user_id,
                            erased_at=instant,
                            expires_at=instant + ERASURE_RETENTION,
                        )
                    )
                user.deletion_retry_at = None
                database.commit()
                processed += 1
        except Exception:
            # Les exceptions SMTP/SQL peuvent contenir des données ou secrets.
            # Le journal signale la panne sans recopier l'exception ni l'identité.
            logger.error(
                "Échec du traitement d'une suppression de compte ; "
                "nouvel essai au prochain passage."
            )
            # Un destinataire en échec ne doit pas occuper les cent premières
            # places à chaque passage et affamer les demandes suivantes.
            try:
                with Session(engine) as retry_database:
                    retry_database.execute(
                        update(User)
                        .where(User.id == user_id, User.deletion_requested_at.is_not(None))
                        .values(deletion_retry_at=instant + timedelta(minutes=5))
                    )
                    retry_database.commit()
            except Exception:
                logger.error("Impossible de programmer la reprise d'une suppression de compte.")
    with Session(engine) as database:
        database.execute(delete(AccountErasure).where(AccountErasure.expires_at <= instant))
        database.execute(delete(AuthRateLimit).where(AuthRateLimit.expires_at <= instant))
        database.commit()
    return processed


async def deletion_loop(
    engine: Engine, settings: Settings, sender: EmailSender, stopped: asyncio.Event
) -> None:
    """Traiter périodiquement les échéances, sans bloquer la boucle HTTP ni perdre la reprise."""
    while not stopped.is_set():
        try:
            await asyncio.to_thread(process_account_deletions, engine, settings, sender)
        except Exception:
            logger.error(
                "Le traitement des suppressions est indisponible ; reprise au prochain passage."
            )
        try:
            await asyncio.wait_for(stopped.wait(), timeout=settings.account_jobs_interval_seconds)
        except TimeoutError:
            pass
