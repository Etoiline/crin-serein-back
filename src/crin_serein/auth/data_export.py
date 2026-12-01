"""Construire une archive privée portable sans sérialiser les secrets des modèles ORM.

Les colonnes autorisées sont explicites. JSON garde les valeurs d'origine et les
montants décimaux exacts ; CSV protège les cellules interprétables comme formules.
L'archive est construite en mémoire et n'est stockée ni envoyée par email.

Les listes de champs constituent le contrat de portabilité : ajouter une colonne ORM ne
l'ajoute pas automatiquement à l'archive. Les photos privées sont jointes séparément et
restent rattachées aux seuls chevaux du compte exporté.
"""

import csv
import io
import json
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy import select
from sqlalchemy.orm import Session

from crin_serein.auth.models import AccountToken, AuthSession, EmailChangeRequest, User
from crin_serein.auth.security import as_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.horses.models import Horse
from crin_serein.horses.photos import add_photos_to_export
from crin_serein.reminders.models import CareReminder, GeneralCareReminder
from crin_serein.terms.models import TermsAcceptance, TermsVersion

# Chaque liste est également l'ordre des colonnes du CSV, y compris quand il est vide.
USER_FIELDS = (
    "id",
    "email",
    "display_name",
    "role",
    "is_active",
    "email_verified_at",
    "created_at",
)
HORSE_FIELDS = (
    "id",
    "name",
    "birth_date",
    "birth_year",
    "sex",
    "breed",
    "notes",
    "created_at",
    "updated_at",
)
CARE_FIELDS = (
    "id",
    "horse_id",
    "care_type_id",
    "care_date",
    "end_date",
    "professional",
    "product",
    "notes",
    "price",
    "created_at",
    "updated_at",
)
REMINDER_FIELDS = (
    "id",
    "horse_id",
    "care_type_id",
    "automatic",
    "due_date",
    "frequency_interval",
    "frequency_unit",
    "created_at",
    "updated_at",
)
GENERAL_FIELDS = (
    "id",
    "care_type_id",
    "frequency_interval",
    "frequency_unit",
    "created_at",
    "updated_at",
)
ACCEPTANCE_FIELDS = ("terms_version_id", "accepted_at", "channel", "context")


def public_value(value: object) -> object:
    """Préserver centimes, dates calendaires et horodatages UTC sans approximation."""
    if isinstance(value, Decimal):
        return format(value, ".2f")
    if isinstance(value, datetime):
        return as_utc(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return value


def records(values: Iterable[object], fields: tuple[str, ...]) -> list[dict[str, object]]:
    """Sélectionner les seuls champs nécessaires avant toute sérialisation JSON ou CSV."""
    return [{field: public_value(getattr(value, field)) for field in fields} for value in values]


def csv_cell(value: object) -> str:
    """Neutraliser les formules sans modifier la copie fidèle disponible dans le JSON."""
    text = "" if value is None else str(value)
    stripped = text.lstrip()
    if text.startswith(("\t", "\r", "\n")) or stripped.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def build_data_export(database: Session, user: User, now: datetime) -> bytes:
    """Exporter le compte courant, toutes ses fiches et leurs références utiles.

    L'appelant réauthentifie et ouvre un instantané PostgreSQL REPEATABLE READ.
    Les sous-requêtes filtrent toujours le propriétaire ; aucune pagination ne
    tronque l'export. Les textes de CGU sont ceux effectivement acceptés.
    """
    horses = select(Horse.id).where(Horse.owner_id == user.id)
    tables = {
        "chevaux": (
            HORSE_FIELDS,
            records(
                database.scalars(select(Horse).where(Horse.owner_id == user.id).order_by(Horse.id)),
                HORSE_FIELDS,
            ),
        ),
        "soins": (
            CARE_FIELDS,
            records(
                database.scalars(
                    select(CareEvent).where(CareEvent.horse_id.in_(horses)).order_by(CareEvent.id)
                ),
                CARE_FIELDS,
            ),
        ),
        "rappels": (
            REMINDER_FIELDS,
            records(
                database.scalars(
                    select(CareReminder)
                    .where(CareReminder.horse_id.in_(horses))
                    .order_by(CareReminder.id)
                ),
                REMINDER_FIELDS,
            ),
        ),
        "reglages_rappels": (
            GENERAL_FIELDS,
            records(
                database.scalars(
                    select(GeneralCareReminder)
                    .where(GeneralCareReminder.owner_id == user.id)
                    .order_by(GeneralCareReminder.id)
                ),
                GENERAL_FIELDS,
            ),
        ),
        "acceptations_cgu": (
            ACCEPTANCE_FIELDS,
            records(
                database.scalars(
                    select(TermsAcceptance)
                    .where(TermsAcceptance.user_id == user.id)
                    .order_by(TermsAcceptance.accepted_at, TermsAcceptance.id)
                ),
                ACCEPTANCE_FIELDS,
            ),
        ),
    }
    payload: dict[str, object] = {
        "format_version": 1,
        "exported_at": as_utc(now).isoformat(),
        "compte": records([user], USER_FIELDS)[0],
        **{name: rows for name, (_, rows) in tables.items()},
        "types_soins": records(
            database.scalars(select(CareType).order_by(CareType.code)), ("id", "code", "label")
        ),
        "textes_cgu": records(
            database.scalars(
                select(TermsVersion)
                .where(
                    TermsVersion.id.in_(
                        select(TermsAcceptance.terms_version_id).where(
                            TermsAcceptance.user_id == user.id
                        )
                    )
                )
                .order_by(TermsVersion.publication_number)
            ),
            ("id", "version", "content", "change_summary", "published_at"),
        ),
        "sessions": records(
            database.scalars(
                select(AuthSession)
                .where(AuthSession.user_id == user.id)
                .order_by(AuthSession.created_at, AuthSession.id)
            ),
            (
                "created_at",
                "last_seen_at",
                "expires_at",
                "revoked_at",
                "remember_me",
                "idle_seconds",
            ),
        ),
        "liens_compte": records(
            database.scalars(
                select(AccountToken)
                .where(AccountToken.user_id == user.id)
                .order_by(AccountToken.created_at, AccountToken.id)
            ),
            ("purpose", "created_at", "expires_at", "used_at"),
        ),
        "changements_email": records(
            database.scalars(
                select(EmailChangeRequest)
                .where(EmailChangeRequest.user_id == user.id)
                .order_by(EmailChangeRequest.created_at, EmailChangeRequest.id)
            ),
            (
                "old_email",
                "new_email",
                "created_at",
                "expires_at",
                "old_confirmed_at",
                "new_confirmed_at",
                "completed_at",
                "cancelled_at",
            ),
        ),
    }
    output = io.BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("donnees.json", json.dumps(payload, ensure_ascii=False, indent=2))
        # Les photos restent des fichiers utilisables, nommés par l'UUID de la fiche.
        add_photos_to_export(archive, database, user.id)
        for name, (fields, rows) in tables.items():
            text = io.StringIO(newline="")
            writer = csv.writer(text, delimiter=";")
            writer.writerow(fields)
            writer.writerows([[csv_cell(row[field]) for field in fields] for row in rows])
            archive.writestr(name + ".csv", text.getvalue().encode("utf-8-sig"))
        archive.writestr(
            "LIRE-MOI.txt",
            (
                "Export personnel Crin Serein — format 1\n\n"
                "donnees.json contient la copie complète des données applicatives exportables.\n"
                "Les CSV UTF-8 utilisent le point-virgule ; les cellules pouvant être interprétées "
                "comme formules sont précédées d'une apostrophe. Le JSON conserve le texte exact.\n"
                "Les prix sont en euros, au centime près. "
                "Les dépenses se recalculent depuis les soins.\n"
                "Les photos sont dans photos/<identifiant du cheval>.webp.\n"
                "Les dates/heures sont en UTC ; les dates de soins restent des dates calendaires.\n"
                "Les rappels exportés sont les règles saisies ; les échéances automatiques se "
                "recalculent à partir des soins et des réglages généraux.\n"
                "Aucun mot de passe, empreinte de secret, cookie ou jeton CSRF n'est exporté.\n"
                "Les échanges de support et traces d'hébergement "
                "se demandent séparément au contact RGPD.\n"
                "Cette archive contient des données personnelles : "
                "conservez-la dans un endroit sûr.\n"
            ).encode(),
        )
    return output.getvalue()
