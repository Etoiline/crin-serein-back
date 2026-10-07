"""Fournir les métadonnées SQLAlchemy utilisées par Alembic."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base commune des modèles qui seront définis avec les fonctionnalités."""
