"""Isoler la remise des emails de la logique des comptes et de leurs secrets.

Le même contrat permet un transport SMTP et une boîte fictive injectée dans les
tests. En développement, Mailpit capture les messages localement. Le transport
réel exige STARTTLS avec vérification du certificat avant toute authentification.
Ce module ne stocke pas les messages et ne constitue pas une file persistante.
"""

import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

from crin_serein.core.config import Settings

logger = logging.getLogger(__name__)


class EmailSender(Protocol):
    """Décrire le contrat minimal d'un transport, sans imposer son implémentation.

    Les tests fournissent une boîte en mémoire respectant send ; aucune connexion
    SMTP ni adresse réelle n'est nécessaire pour vérifier les liens et leurs usages.
    """

    def send(self, recipient: str, subject: str, body: str) -> None:
        """Remettre le texte à une adresse et signaler un échec par une exception.

        body peut contenir un lien personnel : les implémentations ne doivent pas
        journaliser le message ni son destinataire. deliver_email masque ensuite
        les erreurs du transport dans le traitement d'arrière-plan.
        """
        ...


class SmtpEmailSender:
    """Utiliser le transport défini et validé dans Settings.

    Le mode local est limité aux hôtes locaux autorisés pour la capture des essais.
    Le mode smtp utilise le fournisseur configuré, avec identifiants tenus dans
    SecretStr. La vérification des réglages a lieu avant le démarrage de l'API.
    """

    def __init__(self, settings: Settings) -> None:
        """Conserver les réglages injectés, sans connexion réseau au constructeur."""
        self.settings = settings

    def send(self, recipient: str, subject: str, body: str) -> None:
        """Remettre un email texte avec une connexion SMTP limitée à dix secondes.

        En mode réel, create_default_context vérifie la chaîne de confiance et le
        nom de serveur ; login n'a lieu qu'après STARTTLS réussi. En mode local,
        le message est capturé sans authentification, conformément à l'overlay
        Mailpit qui ne configure ni relais ni transfert vers des destinataires.
        """
        message = EmailMessage()
        message["From"] = self.settings.email_from
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(body)
        with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=10) as smtp:
            if self.settings.email_mode == "smtp":
                # Un échec TLS interrompt l'envoi avant les identifiants. Aucun
                # repli vers une connexion non chiffrée n'est proposé au fournisseur.
                smtp.starttls(context=ssl.create_default_context())
                assert self.settings.smtp_username is not None
                assert self.settings.smtp_password is not None
                smtp.login(
                    self.settings.smtp_username, self.settings.smtp_password.get_secret_value()
                )
            smtp.send_message(message)


def deliver_email(sender: EmailSender, recipient: str, subject: str, body: str) -> None:
    """Exécuter la tâche d'envoi après la réponse, sans divulguer une erreur SMTP.

    Les parcours publics gardent une réponse générique indépendante de la latence
    du fournisseur. Une erreur est signalée par un log sans données personnelles ;
    l'utilisateur peut demander un renvoi. BackgroundTasks reste en mémoire : un
    arrêt du processus peut perdre une tâche, ce qui motive une file durable plus tard.
    """
    try:
        sender.send(recipient, subject, body)
    except (OSError, smtplib.SMTPException):
        # Ne pas journaliser l'exception SMTP : elle peut contenir le destinataire ou le contenu.
        logger.error("Échec de remise d'un email d'authentification ; un renvoi est possible.")
