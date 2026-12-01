"""Attribuer un rôle à un compte existant depuis un accès de confiance à la base.

Cet outil d'exploitation ne crée ni compte ni session et n'expose aucun endpoint
public d'attribution. L'email est obligatoire : aucun premier inscrit n'est promu.

Le compte cible doit déjà exister et le rôle doit faire partie du contrat autorisé.
Cette attribution relève de l'exploitation ; les modifications depuis l'interface
passent par les contrôles de session, CSRF et concurrence des routes administratives.
"""

import argparse

from sqlalchemy import Engine, update
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.schemas import EmailInput, UserRole
from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine


def set_user_role(engine: Engine, email: str, role: UserRole) -> None:
    """Mettre à jour le seul compte désigné, ou refuser si l'adresse n'existe pas."""
    normalized = str(EmailInput(email=email).email)
    with Session(engine) as database:
        user_id = database.execute(
            update(User).where(User.email == normalized).values(role=role).returning(User.id)
        ).scalar_one_or_none()
        if user_id is None:
            raise ValueError("Aucun compte ne correspond à cette adresse email.")
        database.commit()


def main() -> None:
    """Exiger une cible explicite et fermer le moteur même en cas de refus."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("email", help="Adresse du compte existant à modifier")
    parser.add_argument("role", choices=("admin", "user"), help="Rôle à attribuer")
    args = parser.parse_args()
    engine = create_database_engine(Settings())
    try:
        set_user_role(engine, args.email, args.role)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    finally:
        engine.dispose()
    print(f"Le rôle {args.role} a été attribué au compte {args.email}.")


if __name__ == "__main__":
    main()
