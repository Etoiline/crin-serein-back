"""Fournir le registre commun des tables déclarées avec SQLAlchemy.

Les classes de modèle héritent de Base et ajoutent leurs tables à Base.metadata.
Alembic utilise ce registre pour vérifier le schéma. Importer Base seul ne charge
pas les modèles : alembic/env.py importe donc explicitement leurs modules.

Un registre unique permet aux clés étrangères de relier les modèles des différents
domaines. Ajouter un nouveau modèle exige aussi de le rendre visible au contexte Alembic
; une déclaration Python seule ne crée aucune table dans la base.
"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Partager les métadonnées entre comptes et futurs modèles métier.

    Cette classe ne crée aucune table. Les services utilisent les migrations ;
    seuls les tests HTTP SQLite construisent un schéma éphémère avec create_all.
    """
