"""Fournir le registre commun des tables SQLAlchemy.

Les imports dans alembic/env.py peuplent Base.metadata pour vérifier le schéma.
Les migrations créent les tables PostgreSQL. Les tests SQLite utilisent create_all
sur leurs bases éphémères.
"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Relier les modèles de tous les domaines dans les mêmes métadonnées."""
