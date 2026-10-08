"""Fournir le registre commun des tables déclarées avec SQLAlchemy.

Les classes de modèle héritent de Base et ajoutent leurs tables à Base.metadata.
Alembic utilise ce registre pour vérifier le schéma. Importer Base seul ne charge
pas les modèles : alembic/env.py importe donc explicitement leurs modules.
"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Partager les métadonnées entre comptes et futurs modèles métier.

    Cette classe ne crée aucune table. Les services utilisent les migrations ;
    seuls les tests HTTP SQLite construisent un schéma éphémère avec create_all.
    """
