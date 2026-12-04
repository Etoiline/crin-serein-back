"""Construire une archive privée portable sans sérialiser les secrets des modèles ORM.

Les colonnes autorisées sont explicites. JSON garde les valeurs d'origine et les
montants décimaux exacts ; CSV protège les cellules interprétables comme formules.
Les lignes sont lues par lots ; deux tampons basculent vers des fichiers temporaires
privés pour éviter les copies complètes en mémoire. Aucun fichier n'est publié.

Les listes de champs constituent le contrat de portabilité : ajouter une colonne ORM ne
l'ajoute pas automatiquement à l'archive. Les photos privées sont jointes séparément et
restent rattachées aux seuls chevaux du compte exporté.
"""

import csv
import json
from collections.abc import Generator, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from tempfile import SpooledTemporaryFile
from typing import IO, Any
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZipFile

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from crin_serein.auth.export_resources import (
    EXPORT_CHUNK_BYTES,
    EXPORT_SPOOL_BYTES,
    ExportBudget,
    export_too_large,
)
from crin_serein.auth.models import AccountToken, AuthSession, EmailChangeRequest, User
from crin_serein.auth.security import as_utc
from crin_serein.care.models import CareEvent, CareType
from crin_serein.db.base import Base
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


def records(values: Iterable[object], fields: tuple[str, ...]) -> Iterator[dict[str, object]]:
    """Sélectionner les seuls champs nécessaires avant toute sérialisation JSON ou CSV."""
    for value in values:
        yield {field: public_value(getattr(value, field)) for field in fields}


def csv_cell(value: object) -> str:
    """Neutraliser les formules sans modifier la copie fidèle disponible dans le JSON."""
    text = "" if value is None else str(value)
    stripped = text.lstrip()
    if text.startswith(("\t", "\r", "\n")) or stripped.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


@dataclass(frozen=True)
class ExportTable:
    """Décrire une liste JSON et son éventuelle copie CSV, avec des colonnes explicites."""

    name: str
    fields: tuple[str, ...]
    query: Select[Any]
    csv: bool = False
    batch_size: int = 100


def selected_fields(model: type[Base], fields: tuple[str, ...]) -> Select[Any]:
    """Lire les seuls champs exportables, sans secret ni photo chargée implicitement."""
    return select(*(getattr(model, field) for field in fields))


def export_tables(user_id: UUID) -> list[ExportTable]:
    """Conserver le format 1 et filtrer toutes les références par leur propriétaire."""
    horses = select(Horse.id).where(Horse.owner_id == user_id)
    care_types = ("id", "code", "label")
    terms = ("id", "version", "content", "change_summary", "published_at")
    sessions = (
        "created_at",
        "last_seen_at",
        "expires_at",
        "revoked_at",
        "remember_me",
        "idle_seconds",
    )
    links = ("purpose", "created_at", "expires_at", "used_at")
    changes = (
        "old_email",
        "new_email",
        "created_at",
        "expires_at",
        "old_confirmed_at",
        "new_confirmed_at",
        "completed_at",
        "cancelled_at",
    )
    return [
        ExportTable(
            "chevaux",
            HORSE_FIELDS,
            selected_fields(Horse, HORSE_FIELDS)
            .where(Horse.owner_id == user_id)
            .order_by(Horse.id),
            csv=True,
        ),
        ExportTable(
            "soins",
            CARE_FIELDS,
            selected_fields(CareEvent, CARE_FIELDS)
            .where(CareEvent.horse_id.in_(horses))
            .order_by(CareEvent.id),
            csv=True,
        ),
        ExportTable(
            "rappels",
            REMINDER_FIELDS,
            selected_fields(CareReminder, REMINDER_FIELDS)
            .where(CareReminder.horse_id.in_(horses))
            .order_by(CareReminder.id),
            csv=True,
        ),
        ExportTable(
            "reglages_rappels",
            GENERAL_FIELDS,
            selected_fields(GeneralCareReminder, GENERAL_FIELDS)
            .where(GeneralCareReminder.owner_id == user_id)
            .order_by(GeneralCareReminder.id),
            csv=True,
        ),
        ExportTable(
            "acceptations_cgu",
            ACCEPTANCE_FIELDS,
            selected_fields(TermsAcceptance, ACCEPTANCE_FIELDS)
            .where(TermsAcceptance.user_id == user_id)
            .order_by(TermsAcceptance.accepted_at, TermsAcceptance.id),
            csv=True,
        ),
        ExportTable(
            "types_soins", care_types, selected_fields(CareType, care_types).order_by(CareType.code)
        ),
        # Une version peut contenir 100 000 caractères : une seule par FETCH
        # évite de multiplier ce maximum par la taille du lot ordinaire.
        ExportTable(
            "textes_cgu",
            terms,
            selected_fields(TermsVersion, terms)
            .where(
                TermsVersion.id.in_(
                    select(TermsAcceptance.terms_version_id).where(
                        TermsAcceptance.user_id == user_id
                    )
                )
            )
            .order_by(TermsVersion.publication_number),
            batch_size=1,
        ),
        ExportTable(
            "sessions",
            sessions,
            selected_fields(AuthSession, sessions)
            .where(AuthSession.user_id == user_id)
            .order_by(AuthSession.created_at, AuthSession.id),
        ),
        ExportTable(
            "liens_compte",
            links,
            selected_fields(AccountToken, links)
            .where(AccountToken.user_id == user_id)
            .order_by(AccountToken.created_at, AccountToken.id),
        ),
        ExportTable(
            "changements_email",
            changes,
            selected_fields(EmailChangeRequest, changes)
            .where(EmailChangeRequest.user_id == user_id)
            .order_by(EmailChangeRequest.created_at, EmailChangeRequest.id),
        ),
    ]


def table_records(
    database: Session, table: ExportTable, budget: ExportBudget
) -> Generator[dict[str, object]]:
    """Utiliser un curseur borné et le fermer même si le budget interrompt une liste."""
    budget.prepare_query(database)
    with database.execute(table.query.execution_options(yield_per=table.batch_size)) as result:
        batches = iter(result.partitions(table.batch_size))
        while True:
            # Ajuster le timeout avant chaque FETCH, même lorsque celui-ci attend
            # la base ; seules les lignes du lot courant restent côté Python.
            budget.prepare_query(database)
            batch = next(batches, None)
            if batch is None:
                break
            for row in records(batch, table.fields):
                budget.count_row()
                yield row


class CsvSink:
    """Encoder chaque ligne CSV en UTF-8 directement dans son membre ZIP."""

    def __init__(self, destination: IO[bytes], budget: ExportBudget) -> None:
        self.destination = destination
        self.budget = budget

    def write(self, text: str) -> int:
        """Compter les octets réels tout en respectant le contrat texte de csv.writer."""
        self.budget.write(self.destination, text.encode("utf-8"))
        return len(text)


def copy_to_archive(source: IO[bytes], archive: ZipFile, name: str, budget: ExportBudget) -> None:
    """Copier le JSON déjà compté sans reconstruire sa chaîne ou ses octets complets."""
    source.seek(0)
    with archive.open(name, "w") as destination:
        while chunk := source.read(EXPORT_CHUNK_BYTES):
            budget.check_time()
            destination.write(chunk)


def build_data_export(
    database: Session, user: User, now: datetime, budget: ExportBudget
) -> IO[bytes]:
    """Terminer un ZIP complet avant la réponse, dans l'instantané fourni par la route.

    Les JSON et CSV partagent une seule lecture de chaque table. Le JSON temporaire
    et le ZIP ont chacun un tampon de 1 Mio puis débordent vers un fichier privé
    supprimé à la fermeture. Une limite atteinte ferme tous les fichiers et curseurs.
    """
    output: IO[bytes] = SpooledTemporaryFile(max_size=EXPORT_SPOOL_BYTES, mode="w+b")
    try:
        with (
            SpooledTemporaryFile(max_size=EXPORT_SPOOL_BYTES, mode="w+b") as document,
            ZipFile(output, "w", compression=ZIP_DEFLATED) as archive,
        ):
            metadata = {
                "format_version": 1,
                "exported_at": as_utc(now).isoformat(),
                "compte": next(records([user], USER_FIELDS)),
            }
            budget.count_row()
            # Retirer seulement l'accolade finale : les listes sont ajoutées une à
            # une, et chaque objet est sérialisé indépendamment du volume total.
            budget.write(document, json.dumps(metadata, ensure_ascii=False, indent=2)[:-1].encode())
            for table in export_tables(user.id):
                budget.write(document, (', "' + table.name + '": [').encode())
                first = True
                # Le CSV est produit pendant la même lecture que sa liste JSON.
                csv_member = archive.open(table.name + ".csv", "w") if table.csv else None
                try:
                    writer = None
                    if csv_member is not None:
                        sink = CsvSink(csv_member, budget)
                        sink.write("\ufeff")
                        writer = csv.writer(sink, delimiter=";")
                        writer.writerow(table.fields)
                    with closing(table_records(database, table, budget)) as rows:
                        for row in rows:
                            encoded = json.dumps(row, ensure_ascii=False, indent=2).encode()
                            budget.write(document, (b"" if first else b",") + encoded)
                            first = False
                            if writer is not None:
                                writer.writerow([csv_cell(row[field]) for field in table.fields])
                finally:
                    if csv_member is not None:
                        csv_member.close()
                budget.write(document, b"]")
            budget.write(document, b"}")
            copy_to_archive(document, archive, "donnees.json", budget)

            def photo_written(size: int) -> None:
                """Inclure les photos dans les deux budgets avant leur compression."""
                budget.count_row()
                budget.count_bytes(size)

            add_photos_to_export(
                archive,
                database,
                user.id,
                before_read=lambda: budget.prepare_query(database),
                on_photo=photo_written,
            )
            readme = (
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
            ).encode()
            budget.count_bytes(len(readme))
            archive.writestr("LIRE-MOI.txt", readme)
        budget.check_time()
        # Les en-têtes et le répertoire ZIP comptent aussi dans la taille finale.
        # Leur volume est borné par le nombre de lignes/photos déjà contrôlé.
        if output.tell() > budget.maximum_bytes:
            raise export_too_large()
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise
