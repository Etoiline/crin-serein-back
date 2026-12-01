"""Borner les textes administratifs et exiger un accord explicite sur une version précise.

L'identifiant de version et l'accord explicite forment la demande d'acceptation. Les
données d'administration portent une révision pour détecter les modifications
concurrentes ; la validation syntaxique ne permet pas de réécrire un texte déjà publié.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from crin_serein.auth.schemas import AuthInput, SetPasswordInput


class TermsDraftInput(AuthInput):
    """Recevoir du texte brut ; aucun HTML fourni par un administrateur n'est exécuté."""

    version: str = Field(min_length=1, max_length=40)
    content: str = Field(min_length=1, max_length=100000)
    change_summary: str = Field(min_length=1, max_length=3000)
    requires_acceptance: StrictBool

    @field_validator("version", "content", "change_summary")
    @classmethod
    def clean_text(cls, value: str) -> str:
        """Refuser les textes vides et NUL sans altérer les paragraphes du document."""
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("Un texte non vide sans caractère nul est nécessaire")
        return value


class TermsRevisionInput(AuthInput):
    """Éviter qu'un onglet ancien modifie ou publie un brouillon changé entre-temps."""

    revision: int = Field(strict=True, ge=1)


class TermsDraftUpdateInput(TermsDraftInput, TermsRevisionInput):
    """Remplacer le brouillon seulement depuis sa révision actuellement affichée."""


class TermsAcceptanceInput(AuthInput):
    """Désigner le texte affiché et refuser une case décochée ou un booléen converti."""

    terms_version_id: UUID
    accepted: StrictBool

    @field_validator("accepted")
    @classmethod
    def require_acceptance(cls, value: bool) -> bool:
        """Exiger True sans assimiler silence, chaîne ou nombre à une acceptation."""
        if not value:
            raise ValueError("L'acceptation explicite des CGU est nécessaire")
        return value


class RegistrationConfirmationInput(SetPasswordInput, TermsAcceptanceInput):
    """Confirmer ensemble le compte, le mot de passe et les CGU effectivement présentées."""


class TermsSummary(BaseModel):
    """Décrire une version sans charger son texte complet dans toutes les listes."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    version: str
    change_summary: str
    requires_acceptance: bool
    revision: int
    created_at: datetime
    updated_at: datetime
    published_at: datetime | None
    publication_number: int | None


class TermsDocument(TermsSummary):
    """Fournir le texte exact pour lecture, édition ou acceptation."""

    content: str


class TermsList(BaseModel):
    """Présenter les versions administratives avec pagination bornée."""

    items: list[TermsSummary]
    total: int
    offset: int
    limit: int


class AcceptanceView(BaseModel):
    """Relier une preuve à sa version archivée, sans exposer d'autres comptes."""

    terms_version_id: UUID
    version: str
    accepted_at: datetime
    channel: str
    context: str


class TermsStatus(BaseModel):
    """Distinguer le dernier texte publié de l'obligation contractuelle du compte."""

    current: TermsDocument | None
    acceptance_required: bool
    acceptances: list[AcceptanceView]
