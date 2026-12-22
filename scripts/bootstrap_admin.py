"""Créer le premier administrateur depuis une console de confiance après les migrations.

L'exploitant atteste qu'il contrôle la boîte indiquée. Cela permet la première
connexion avant de configurer les emails et de publier les CGU. La commande
ne crée ni texte, ni preuve d'accord, ni session et ne modifie aucun compte.
"""

import argparse
import sys
import warnings
from getpass import GetPassWarning, getpass

from pydantic import ValidationError
from sqlalchemy import Engine, exists, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from crin_serein.admin.services import lock_admin_changes
from crin_serein.auth.models import User
from crin_serein.auth.schemas import EmailInput
from crin_serein.auth.security import hash_password, now_utc, validate_new_password
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from crin_serein.demo.models import DemoState


def bootstrap_admin(engine: Engine, settings: Settings, email: str, password: str) -> None:
    """Insérer une identité neuve uniquement tant qu'aucun compte n'est vérifié."""
    if settings.demo_mode:
        raise ValueError("La démonstration ne peut pas recevoir d'administrateur.")
    address = EmailInput(email=email).email
    # La politique et le hachage sont ceux de la confirmation ordinaire.
    # Terminer le calcul avant de réserver le verrou d'administration.
    encoded = hash_password(validate_new_password(password, address))
    with Session(engine) as database, database.begin():
        # Sur une base vide, aucun compte ne peut servir de verrou de ligne.
        # Deux commandes concurrentes doivent vérifier l'état l'une après l'autre,
        # même si les adresses diffèrent. SQLite réserve l'écriture dès le début.
        if engine.dialect.name == "sqlite":
            database.execute(text("BEGIN IMMEDIATE"))
        else:
            lock_admin_changes(database)
        if database.get(DemoState, 1) is not None:
            raise ValueError("Cette base est réservée à la démonstration.")
        if database.scalar(
            select(exists().where(or_(User.role == "admin", User.email_verified_at.is_not(None))))
        ):
            raise ValueError(
                "Un administrateur ou un compte vérifié existe déjà. "
                "Utilisez la gestion des rôles pour un compte existant."
            )
        # Une ancienne installation a pu conserver des demandes non confirmées.
        # Elles ne bloquent pas une autre adresse et ne sont jamais promues.
        if database.scalar(select(exists().where(User.email == address))):
            raise ValueError("Cette adresse est déjà utilisée. Choisissez une adresse libre.")
        now = now_utc()
        database.add(
            User(
                email=address,
                role="admin",
                password_hash=encoded,
                email_verified_at=now,
                created_at=now,
                is_active=True,
            )
        )


def main() -> None:
    """Demander une confirmation locale et ne jamais placer le secret dans les arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    # argparse reprend normalement les arguments inconnus dans son erreur.
    # Éviter de recopier un mot de passe transmis par mégarde dans les journaux.
    if any(arg not in {"-h", "--help"} for arg in sys.argv[1:]):
        parser.error("Cette commande est interactive. Lancez-la sans argument.")
    parser.parse_args()
    try:
        settings = Settings()
        if settings.demo_mode:
            parser.error("La démonstration ne peut pas recevoir d'administrateur.")
        address = EmailInput(email=input("Adresse du premier administrateur : ").strip()).email
        if input("Tapez OUI pour confirmer que vous avez vérifié cette boîte : ") != "OUI":
            parser.error("Création annulée.")
        # Si le terminal ne sait pas masquer la frappe, getpass peut revenir à
        # une lecture visible. Interrompre la commande avant ce mode de secours.
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("Mot de passe (15 à 128 caractères) : ")
            if password != getpass("Confirmez le mot de passe : "):
                parser.error("Les mots de passe diffèrent.")
        engine = create_database_engine(settings)
        try:
            bootstrap_admin(engine, settings, address, password)
        finally:
            engine.dispose()
    except (EOFError, GetPassWarning, KeyboardInterrupt):
        parser.error("Création interrompue. Utilisez un terminal interactif avec saisie masquée.")
    except ValidationError:
        parser.error("Vérifiez la configuration de l'API et le format de l'adresse email.")
    except SQLAlchemyError:
        # Les exceptions du pilote peuvent inclure les paramètres de l'INSERT.
        parser.error("Création impossible. Vérifiez la base, les migrations et l'adresse choisie.")
    except ValueError as error:
        parser.error(str(error))
    print("Administrateur créé. Connectez-vous puis ouvrez /admin/cgu pour publier vos CGU.")


if __name__ == "__main__":
    main()
