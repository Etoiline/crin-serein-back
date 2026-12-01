"""Traiter les échéances ou copier/réappliquer le registre minimal d'effacement.

Le registre exporté doit être stocké hors des sauvegardes PostgreSQL restaurées,
avec accès restreint et rotation de trente jours. Aucune commande ne lit ni
n'envoie les carnets. replay doit précéder la réouverture d'une base restaurée.

Le registre sert à réappliquer les effacements après restauration d'une sauvegarde, sans
réintroduire les comptes concernés. Il complète le traitement des échéances et ne
remplace ni la sauvegarde du carnet ni la politique de rétention de l'hébergeur.
"""

import argparse
import json
from datetime import datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from crin_serein.auth.deletion import erase_account, process_account_deletions
from crin_serein.auth.emails import SmtpEmailSender
from crin_serein.auth.models import AccountErasure, User
from crin_serein.auth.security import as_utc, now_utc
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine


def export_registry(engine: Engine, destination: Path) -> None:
    """Écrire atomiquement les seules références encore utiles contre une restauration."""
    with Session(engine) as database:
        records = [
            {
                "user_id": str(row.user_id),
                "erased_at": as_utc(row.erased_at).isoformat(),
                "expires_at": as_utc(row.expires_at).isoformat(),
            }
            for row in database.scalars(
                select(AccountErasure)
                .where(AccountErasure.expires_at > now_utc())
                .order_by(AccountErasure.user_id)
            )
        ]
    temporary = destination.with_name(destination.name + ".tmp")
    temporary.write_text(
        json.dumps({"format_version": 1, "erasures": records}, indent=2), encoding="utf-8"
    )
    temporary.replace(destination)


def replay_registry(engine: Engine, source: Path) -> int:
    """Valider tout le registre avant une purge atomique des seuls UUID déjà effacés."""
    payload = json.loads(source.read_text(encoding="utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("format_version") != 1
        or not isinstance(payload.get("erasures"), list)
    ):
        raise ValueError("Le registre d'effacement est invalide.")
    records = []
    for row in payload["erasures"]:
        if not isinstance(row, dict):
            raise ValueError("Le registre d'effacement est invalide.")
        user_id = UUID(row["user_id"])
        erased = as_utc(datetime.fromisoformat(row["erased_at"]))
        expires = as_utc(datetime.fromisoformat(row["expires_at"]))
        if expires <= erased:
            raise ValueError("Les dates du registre d'effacement sont invalides.")
        records.append((user_id, erased, expires))
    count = 0
    with Session(engine) as database:
        for user_id, erased, expires in records:
            user = database.scalar(select(User).where(User.id == user_id).with_for_update())
            if user is not None:
                erase_account(database, user_id)
                count += 1
            if expires > now_utc():
                database.merge(
                    AccountErasure(user_id=user_id, erased_at=erased, expires_at=expires)
                )
        database.commit()
    return count


def main() -> None:
    """Exiger un mode et un chemin explicites, sans afficher les données du registre."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="operation", required=True)
    subparsers.add_parser("process", help="Traiter un passage des échéances et notifications")
    for operation in ("export-registry", "replay-registry"):
        command = subparsers.add_parser(operation)
        command.add_argument("path", type=Path, help="Fichier hors des sauvegardes PostgreSQL")
    args = parser.parse_args()
    settings = Settings()
    engine = create_database_engine(settings)
    try:
        if args.operation == "process":
            if settings.email_mode == "disabled":
                parser.exit(1, "Le transport email doit être configuré avant le traitement.\n")
            count = process_account_deletions(engine, settings, SmtpEmailSender(settings))
            print(f"Comptes traités : {count}")
        elif args.operation == "export-registry":
            export_registry(engine, args.path)
            print("Registre minimal exporté.")
        else:
            print(f"Effacements réappliqués : {replay_registry(engine, args.path)}")
    except Exception:
        # Ne pas recopier une erreur SQL, SMTP ou un contenu JSON personnel.
        parser.exit(1, "L'opération a échoué ; vérifier la configuration et le registre.\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
