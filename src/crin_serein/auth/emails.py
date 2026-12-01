"""Isoler la remise des emails de la logique des comptes et de leurs secrets.

Le même contrat permet un transport SMTP et une boîte fictive injectée dans les
tests. En développement, Mailpit capture les messages localement. Le transport
réel exige STARTTLS avec vérification du certificat avant toute authentification.
Ce module ne stocke pas les messages et ne constitue pas une file persistante.

Une erreur de transport est traduite sans recopier identifiants, destinataires ou liens
dans les journaux. Les reprises persistantes nécessaires à la suppression de compte
appartiennent à deletion.py, au-dessus de cette couche de remise.
"""

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid
from importlib.resources import files
from typing import Protocol

from crin_serein.auth.email_templates import EmailContent, render_email
from crin_serein.core.config import Settings

logger = logging.getLogger(__name__)


class EmailSender(Protocol):
    """Décrire le contrat minimal d'un transport, sans imposer son implémentation.

    Les tests fournissent une boîte en mémoire respectant send ; aucune connexion
    SMTP ni adresse réelle n'est nécessaire pour vérifier les liens et leurs usages.
    """

    def send(self, recipient: str, content: EmailContent) -> None:
        """Remettre le contenu structuré et signaler un échec par une exception.

        content peut contenir un lien personnel : les implémentations ne doivent pas
        journaliser le message ni son destinataire. deliver_email masque ensuite
        les erreurs du transport dans le traitement d'arrière-plan.
        """
        ...


def build_email_message(sender: str, recipient: str, content: EmailContent) -> EmailMessage:
    """Assembler texte, HTML et logo embarqué dans une structure MIME standard.

    multipart/alternative laisse le lecteur choisir sa représentation. La partie
    HTML devient multipart/related pour inclure le PNG référencé par son CID unique.
    Le logo reste une image inline, sans pièce jointe indépendante ni URL externe.
    Le texte complet fonctionne même si le HTML ou les images sont désactivés.
    """
    logo_cid = make_msgid(domain="crin-serein.invalid")
    rendered = render_email(content, logo_cid[1:-1])
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = content.subject
    if content.reply_to is not None:
        message["Reply-To"] = content.reply_to
    message.set_content(rendered.text)
    message.add_alternative(rendered.html, subtype="html")
    html_part = list(message.iter_parts())[-1]
    html_part.add_related(
        files("crin_serein.auth").joinpath("assets/logo.png").read_bytes(),
        maintype="image",
        subtype="png",
        cid=logo_cid,
        disposition="inline",
        filename="crin-serein.png",
    )
    return message


class SmtpEmailSender:
    """Utiliser le transport défini et validé dans Settings.

    Le mode local est limité aux hôtes locaux autorisés pour la capture des essais.
    Le mode smtp utilise le fournisseur configuré, avec identifiants tenus dans
    SecretStr. La vérification des réglages a lieu avant le démarrage de l'API.
    """

    def __init__(self, settings: Settings) -> None:
        """Conserver les réglages injectés, sans connexion réseau au constructeur."""
        self.settings = settings

    def send(self, recipient: str, content: EmailContent) -> None:
        """Remettre l'email texte/HTML avec une connexion SMTP limitée à dix secondes.

        En mode réel, create_default_context vérifie la chaîne de confiance et le
        nom de serveur ; login n'a lieu qu'après STARTTLS réussi. En mode local,
        le message est capturé sans authentification, conformément à l'overlay
        Mailpit qui ne configure ni relais ni transfert vers des destinataires.
        """
        message = build_email_message(self.settings.email_from, recipient, content)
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


def deliver_email(sender: EmailSender, recipient: str, content: EmailContent) -> None:
    """Exécuter la tâche d'envoi après la réponse, sans divulguer une erreur SMTP.

    Les parcours publics gardent une réponse générique indépendante de la latence
    du fournisseur. Une erreur est signalée par un log sans données personnelles ;
    l'utilisateur peut demander un renvoi. BackgroundTasks reste en mémoire : un
    arrêt du processus peut perdre une tâche, ce qui motive une file durable plus tard.
    """
    try:
        sender.send(recipient, content)
    except (OSError, smtplib.SMTPException):
        # Ne pas journaliser l'exception SMTP : elle peut contenir le destinataire ou le contenu.
        logger.error("Échec de remise d'un email d'authentification ; un renvoi est possible.")
