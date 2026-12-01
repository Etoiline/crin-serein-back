"""Exposer les CGU publiées, l'historique privé et les brouillons administratifs.

La lecture légale et la sécurité du compte restent possibles avant acceptation.
Les écritures utilisent CSRF et relisent les droits sous verrou.

Une publication possède un texte figé, distinct du brouillon éditable. Le numéro de
révision transmis par l'administration détecte une édition concurrente ; la preuve
d'accord désigne exactement la version présentée au compte.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from crin_serein.auth.account_services import lock_account
from crin_serein.auth.dependencies import (
    CsrfSession,
    CurrentUser,
    Database,
    TermsAdminUser,
)
from crin_serein.auth.schemas import AuthView, ErrorView
from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error, auth_view
from crin_serein.terms.models import TermsVersion
from crin_serein.terms.schemas import (
    TermsAcceptanceInput,
    TermsDocument,
    TermsDraftInput,
    TermsDraftUpdateInput,
    TermsList,
    TermsRevisionInput,
    TermsStatus,
    TermsSummary,
)
from crin_serein.terms.services import (
    account_terms,
    check_terms_admin,
    current_terms,
    publish_draft,
    record_acceptance,
    save_draft,
)

router = APIRouter(
    tags=["CGU"],
    responses={status: {"model": ErrorView} for status in (401, 403, 404, 409, 415, 422, 503)},
)


@router.get("/terms/current", response_model=TermsDocument | None)
def read_current_terms(database: Database) -> TermsDocument | None:
    """Rendre le texte courant lisible avant inscription et pendant une demande d'accord."""
    current = current_terms(database)
    return TermsDocument.model_validate(current) if current else None


@router.get("/terms/{terms_id}", response_model=TermsDocument)
def read_published_terms(terms_id: UUID, database: Database) -> TermsDocument:
    """Conserver les liens vers les anciennes versions sans révéler les brouillons."""
    version = database.scalar(
        select(TermsVersion).where(
            TermsVersion.id == terms_id, TermsVersion.published_at.is_not(None)
        )
    )
    if version is None:
        raise auth_error(404, "terms_not_found", "Cette version des CGU est introuvable.")
    return TermsDocument.model_validate(version)


@router.get("/auth/terms", response_model=TermsStatus)
def read_account_terms(database: Database, user: CurrentUser) -> TermsStatus:
    """Présenter le texte et les preuves du compte connecté, même si un accord manque."""
    return account_terms(database, user)


@router.post("/auth/terms/accept", response_model=AuthView)
def accept_terms(
    payload: TermsAcceptanceInput,
    database: Database,
    csrf: CsrfSession,
    known_user: CurrentUser,
) -> AuthView:
    """Confirmer l'accord avant de rendre au web une session à jour."""
    now = now_utc()
    user, current = lock_account(database, known_user, csrf, now)
    record_acceptance(database, user, payload.terms_version_id, now, "account")
    database.commit()
    return auth_view(user, current, database)


@router.get("/admin/terms", response_model=TermsList)
def list_terms(
    database: Database,
    admin: TermsAdminUser,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> TermsList:
    """Paginer les versions, brouillons compris, sans exposer tous les textes à la fois."""
    versions = database.scalars(
        select(TermsVersion)
        .order_by(TermsVersion.created_at.desc(), TermsVersion.id)
        .offset(offset)
        .limit(limit)
    )
    return TermsList(
        items=[TermsSummary.model_validate(version) for version in versions],
        total=database.scalar(select(func.count()).select_from(TermsVersion)) or 0,
        offset=offset,
        limit=limit,
    )


@router.get("/admin/terms/{terms_id}", response_model=TermsDocument)
def read_admin_terms(terms_id: UUID, database: Database, admin: TermsAdminUser) -> TermsDocument:
    """Charger un seul brouillon ou document publié pour édition ou prévisualisation."""
    version = database.get(TermsVersion, terms_id)
    if version is None:
        raise auth_error(404, "terms_not_found", "Cette version des CGU est introuvable.")
    return TermsDocument.model_validate(version)


@router.post("/admin/terms", response_model=TermsDocument, status_code=201)
def create_terms(
    payload: TermsDraftInput, database: Database, csrf: CsrfSession, admin: TermsAdminUser
) -> TermsDocument:
    """Préparer une nouvelle version sans changer le contrat des utilisateurs."""
    check_terms_admin(database, admin, csrf)
    return TermsDocument.model_validate(save_draft(database, payload))


@router.put("/admin/terms/{terms_id}", response_model=TermsDocument)
def update_terms(
    terms_id: UUID,
    payload: TermsDraftUpdateInput,
    database: Database,
    csrf: CsrfSession,
    admin: TermsAdminUser,
) -> TermsDocument:
    """Sauvegarder uniquement la révision connue d'un brouillon encore éditable."""
    check_terms_admin(database, admin, csrf)
    return TermsDocument.model_validate(save_draft(database, payload, terms_id, payload.revision))


@router.post("/admin/terms/{terms_id}/publish", response_model=TermsDocument)
def publish_terms(
    terms_id: UUID,
    payload: TermsRevisionInput,
    database: Database,
    csrf: CsrfSession,
    admin: TermsAdminUser,
) -> TermsDocument:
    """Publier le texte prévisualisé avec effet immédiat et sans modifier les accords passés."""
    check_terms_admin(database, admin, csrf)
    return TermsDocument.model_validate(publish_draft(database, terms_id, payload.revision))
