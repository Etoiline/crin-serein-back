"""Amorcer la première installation de la pile Playwright après les migrations.

Ce module est réservé à l'image de développement. Il appelle la fonction de
la commande opérateur sans ajouter de route HTTP ni de mot de passe permanent.
La publication des CGU et la création du compte utilisateur restent à réaliser
depuis les formulaires du site.
"""

import os
import re

from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from scripts.bootstrap_admin import bootstrap_admin


def main() -> None:
    """Refuser la base habituelle et tout envoi de mail hors de la pile jetable."""
    password = os.environ.get("CRIN_E2E_ADMIN_PASSWORD")
    if not password:
        raise ValueError("Lancer cet outil avec scripts/verify_ci.py --e2e")
    # Les paramètres viennent du conteneur temporaire. Même un lancement
    # manuel ne doit pas lire le fichier .env du dépôt de développement.
    settings = Settings(_env_file=None)
    if not (
        settings.environment == "development"
        and settings.postgres_host == "db"
        and re.fullmatch(r"crin_e2e_[0-9a-f]{32}", settings.postgres_db)
        and settings.email_mode == "local"
        and settings.smtp_host == "mailpit"
        and settings.trusted_proxy_secret is not None
    ):
        raise ValueError("Amorçage réservé à la pile temporaire de tests web")

    # Utiliser le compte SQL limité de l'API. bootstrap_admin vérifie aussi
    # l'absence de compte vérifié sous verrou et applique la politique Argon2.
    engine = create_database_engine(settings)
    try:
        bootstrap_admin(engine, settings, "admin@example.com", password)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
