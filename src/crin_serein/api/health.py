"""Séparer la disponibilité du processus de celle de la base de données.

GET /health sert à observer le processus sans dépendance SQL. GET /health/ready exécute
SELECT 1 et renvoie 503 si la connexion échoue ; il ne valide ni une migration complète
ni un parcours métier.
"""

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from crin_serein.db.session import get_engine

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Santé"])


class HealthResponse(BaseModel):
    """Indiquer que le processus HTTP répond."""

    status: Literal["ok"] = "ok"


class ReadinessResponse(BaseModel):
    """Indiquer que l'API peut également joindre la base de données."""

    status: Literal["ready"] = "ready"
    database: Literal["ok"] = "ok"


@router.get("/health", response_model=HealthResponse, summary="Vérifier le processus API")
def health() -> HealthResponse:
    """Répondre même lorsque PostgreSQL est indisponible."""
    return HealthResponse()


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="Vérifier la connexion PostgreSQL",
    responses={503: {"description": "PostgreSQL est indisponible"}},
)
def readiness(engine: Annotated[Engine, Depends(get_engine)]) -> ReadinessResponse:
    """Vérifier une connexion réelle sans exposer les détails techniques d'une panne."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as error:
        logger.warning("Le contrôle PostgreSQL a échoué (%s).", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from None
    return ReadinessResponse()
