"""Coordonner les publications et les accords sans accepter un texte à la place du client.

Le numéro de la dernière modification importante constitue le seuil contractuel.
Accepter une correction publiée après ce seuil couvre les mêmes obligations.

La publication et l'acceptation utilisent le même ordre de coordination pour éviter
d'enregistrer un accord sur un texte devenu ancien. Une répétition d'acceptation
conserve la preuve d'origine plutôt que de réécrire son premier horodatage.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crin_serein.auth.account_services import lock_account
from crin_serein.auth.models import AuthSession, User
from crin_serein.auth.security import now_utc
from crin_serein.auth.services import auth_error
from crin_serein.terms.models import TermsAcceptance, TermsRegistry, TermsVersion
from crin_serein.terms.schemas import (
    AcceptanceView,
    TermsDocument,
    TermsDraftInput,
    TermsStatus,
)


def current_terms(database: Session) -> TermsVersion | None:
    """Lire la dernière publication confirmée, indépendamment de tout brouillon."""
    return database.scalar(
        select(TermsVersion)
        .where(TermsVersion.published_at.is_not(None))
        .order_by(TermsVersion.publication_number.desc())
        .limit(1)
    )


def acceptance_required(database: Session, user_id: UUID) -> bool:
    """Comparer les deux seuils dans une seule instruction, sans cache contractuel.

    Les numéros publiés sont strictement positifs. Le zéro représente donc l'absence
    de publication ou d'accord et laisse le premier administrateur publier les CGU.
    Les sous-requêtes partagent le même instantané SQL pour cette comparaison.
    """
    required = (
        select(func.max(TermsVersion.publication_number)).where(
            TermsVersion.requires_acceptance.is_(True), TermsVersion.published_at.is_not(None)
        )
    ).scalar_subquery()
    accepted = (
        select(func.max(TermsVersion.publication_number))
        .join(TermsAcceptance, TermsAcceptance.terms_version_id == TermsVersion.id)
        .where(TermsAcceptance.user_id == user_id)
        .scalar_subquery()
    )
    return bool(database.scalar(select(func.coalesce(accepted, 0) < func.coalesce(required, 0))))


def account_terms(database: Session, user: User) -> TermsStatus:
    """Renvoyer le document courant et toutes les preuves de ce seul compte."""
    current = current_terms(database)
    rows = database.execute(
        select(TermsAcceptance, TermsVersion.version)
        .join(TermsVersion, TermsAcceptance.terms_version_id == TermsVersion.id)
        .where(TermsAcceptance.user_id == user.id)
        .order_by(TermsVersion.publication_number.desc())
    )
    return TermsStatus(
        current=TermsDocument.model_validate(current) if current else None,
        acceptance_required=acceptance_required(database, user.id),
        acceptances=[
            AcceptanceView(
                terms_version_id=acceptance.terms_version_id,
                version=version,
                accepted_at=acceptance.accepted_at,
                channel=acceptance.channel,
                context=acceptance.context,
            )
            for acceptance, version in rows
        ],
    )


def lock_publications(database: Session) -> TermsRegistry:
    """Sérialiser acceptations et publications, y compris sur une base neuve.

    PostgreSQL conserve ce verrou jusqu'au commit. L'insertion idempotente couvre
    aussi les bases SQLite éphémères des tests, créées sans passage par Alembic.
    """
    insert = postgres_insert if database.get_bind().dialect.name == "postgresql" else sqlite_insert
    database.execute(
        insert(TermsRegistry)
        .values(id=1, publication_count=0)
        .on_conflict_do_nothing(index_elements=["id"])
    )
    registry = database.scalar(
        select(TermsRegistry)
        .where(TermsRegistry.id == 1)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    assert registry is not None
    return registry


def record_acceptance(
    database: Session,
    user: User,
    terms_version_id: UUID,
    now: datetime,
    context: str,
) -> None:
    """Enregistrer seulement le texte courant ; une publication concurrente est signalée.

    L'appelant verrouille le compte avant ce verrou commun, puis confirme la même
    transaction. Une répétition conserve le premier horodatage et son contexte.
    """
    lock_publications(database)
    current = current_terms(database)
    if current is None:
        raise auth_error(503, "terms_unavailable", "Les CGU ne sont pas encore disponibles.")
    if current.id != terms_version_id:
        raise auth_error(409, "terms_changed", "Les CGU ont changé. Consultez la nouvelle version.")
    existing = database.scalar(
        select(TermsAcceptance.id).where(
            TermsAcceptance.user_id == user.id,
            TermsAcceptance.terms_version_id == current.id,
        )
    )
    if existing is None:
        database.add(
            TermsAcceptance(
                user_id=user.id,
                terms_version_id=current.id,
                accepted_at=now,
                channel="web",
                context=context,
            )
        )
        database.flush()


def check_terms_admin(database: Session, admin: User, csrf: AuthSession) -> None:
    """Relire le rôle et la session sous verrou avant toute écriture administrative."""
    locked, _ = lock_account(database, admin, csrf, now_utc())
    if locked.role != "admin":
        raise auth_error(403, "admin_required", "Cet espace est réservé aux administrateurs.")


def save_draft(
    database: Session,
    payload: TermsDraftInput,
    terms_id: UUID | None = None,
    revision: int | None = None,
) -> TermsVersion:
    """Créer ou remplacer un brouillon sans modifier une version déjà publiée."""
    now = now_utc()
    if terms_id is None:
        draft = TermsVersion(
            created_at=now,
            updated_at=now,
            **payload.model_dump(
                include={"version", "content", "change_summary", "requires_acceptance"}
            ),
        )
        database.add(draft)
    else:
        draft = editable_draft(database, terms_id, revision)
        for name in ("version", "content", "change_summary", "requires_acceptance"):
            setattr(draft, name, getattr(payload, name))
        draft.revision += 1
        draft.updated_at = now
    try:
        database.commit()
    except IntegrityError:
        database.rollback()
        raise auth_error(409, "terms_version_exists", "Ce numéro de version existe déjà.") from None
    database.refresh(draft)
    return draft


def editable_draft(database: Session, terms_id: UUID, revision: int | None) -> TermsVersion:
    """Refuser un document absent, publié ou changé depuis sa dernière lecture."""
    draft = database.scalar(
        select(TermsVersion)
        .where(TermsVersion.id == terms_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if draft is None:
        raise auth_error(404, "terms_not_found", "Cette version des CGU est introuvable.")
    if draft.published_at is not None:
        raise auth_error(409, "terms_published", "Une version publiée ne peut plus être modifiée.")
    if draft.revision != revision:
        raise auth_error(409, "terms_draft_changed", "Ce brouillon a changé. Rechargez-le.")
    return draft


def publish_draft(database: Session, terms_id: UUID, revision: int) -> TermsVersion:
    """Publier immédiatement et figer le texte ; le premier texte exige toujours un accord."""
    registry = lock_publications(database)
    draft = editable_draft(database, terms_id, revision)
    registry.publication_count += 1
    draft.publication_number = registry.publication_count
    draft.requires_acceptance = draft.requires_acceptance or registry.publication_count == 1
    draft.published_at = now_utc()
    draft.updated_at = draft.published_at
    draft.revision += 1
    database.commit()
    database.refresh(draft)
    return draft
