"""Borner les demandes d'export et de fermeture, sans cible de compte fournie par le client.

Les entrées héritent du contrat strict de l'authentification ; confirmed exige un vrai
booléen. Les sorties décrivent les compteurs et échéances établis par le serveur, sans
permettre au client de choisir l'identité à exporter ou à supprimer.
"""

from datetime import datetime

from pydantic import BaseModel, Field, SecretStr

from crin_serein.auth.schemas import AuthInput


class AccountPasswordInput(AuthInput):
    """Réauthentifier le propriétaire avant une copie complète ou une fermeture."""

    current_password: SecretStr = Field(min_length=1, max_length=128)


class AccountDeletionInput(AccountPasswordInput):
    """Exiger une confirmation booléenne explicite, sans conversion de chaîne."""

    confirmed: bool = Field(strict=True)


class AccountDataSummary(BaseModel):
    """Présenter le périmètre privé et les modalités effectives avant confirmation."""

    horses: int
    care_events: int
    reminders: int
    general_reminders: int
    deletion_delay_days: int = 7
    reminder_hours_before: int = 24
    support_email: str


class AccountDeletionView(BaseModel):
    """Confirmer les dates enregistrées avant de retirer la session du navigateur."""

    requested_at: datetime
    scheduled_at: datetime
    support_email: str
