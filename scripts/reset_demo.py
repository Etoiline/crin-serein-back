"""Restaurer explicitement les données fictives avec les mêmes garde-fous que le serveur."""

from crin_serein.core.config import get_settings
from crin_serein.db.session import create_database_engine
from crin_serein.demo.seed import seed_demo


def main() -> None:
    """Ne permettre la restauration que sur une instance configurée en démonstration."""
    settings = get_settings()
    engine = create_database_engine(settings)
    try:
        seed_demo(engine, settings, force=True)
    finally:
        engine.dispose()
    print("Le carnet fictif de démonstration a été restauré.")


if __name__ == "__main__":
    main()
