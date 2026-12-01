"""Sélectionner les informations de compte consultables par un administrateur.

Les comptes non vérifiés et désactivés figurent aussi dans la liste. Les secrets,
empreintes de mots de passe et sessions restent exclus de ces contrats de sortie.

Ces vues distinguent la liste paginée de la demande de modification du rôle et de l'état
actif. La validation du corps ne vaut pas autorisation : les droits de l'appelant sont
revérifiés dans les services.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from crin_serein.auth.schemas import AuthInput, UserRole


class AdminUserInput(AuthInput):
    """Modifier uniquement le rôle et l'accès, sans accepter d'autres champs du compte."""

    role: UserRole
    is_active: bool = Field(strict=True)


class AdminUserView(BaseModel):
    """Décrire l'identité, le rôle et l'état d'un compte, sans donnée d'authentification."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    display_name: str | None
    role: UserRole
    is_active: bool
    email_verified_at: datetime | None
    created_at: datetime
    deletion_requested_at: datetime | None
    deletion_scheduled_at: datetime | None
    deletion_reminder_sent_at: datetime | None


class UserListView(BaseModel):
    """Borner chaque réponse et compter les comptes filtrés avant la pagination."""

    items: list[AdminUserView]
    total: int
    offset: int
    limit: int
