"""Mémoriser la dernière restauration pour la reprendre après un redémarrage.

La contrainte id = 1 fait de cette table un repère unique, partagé par les workers. Son
horodatage permet de décider si la restauration quotidienne a déjà eu lieu sans dépendre
de la durée de vie d'un processus HTTP.
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Integer
from sqlalchemy.orm import Mapped, mapped_column

from crin_serein.db.base import Base


class DemoState(Base):
    """Sérialiser les restaurations quotidiennes dans une seule transaction SQL."""

    __tablename__ = "demo_state"
    __table_args__ = (CheckConstraint("id = 1", name="ck_demo_state_singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reset_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
