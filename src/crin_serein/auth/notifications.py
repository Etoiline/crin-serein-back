"""Préparer les messages de compte et les planifier après confirmation en base.

Les services choisissent le contenu ; ce module ne crée ni compte ni preuve.
L'origine et les durées viennent de Settings. La remise utilise le transport injecté
dans l'application et reste une tâche en mémoire, sans garantie de reprise après arrêt.
"""

from typing import cast

from fastapi import BackgroundTasks, Request

from crin_serein.auth.email_templates import EmailAction, EmailContent
from crin_serein.auth.emails import EmailSender, deliver_email
from crin_serein.auth.services import auth_error
from crin_serein.core.config import Settings

# Même réponse publique pour une demande acceptée, un doublon ou un quota email dépassé.
EMAIL_MESSAGE = (
    "Si cette adresse peut recevoir ce message, un email vous sera envoyé. "
    "Consultez aussi les indésirables."
)


def email_duration(seconds: int) -> str:
    """Afficher la durée configurée avec la plus grande unité entière disponible.

    Les réglages sont en secondes pour les contrôles serveur. Le texte du message
    suit ces réglages, afin de ne pas annoncer 24 heures ou 30 minutes après une
    modification de configuration ; aucune valeur secrète n'entre dans ce libellé.
    """
    if seconds % 3600 == 0:
        return f"{seconds // 3600} heures"
    if seconds % 60 == 0:
        return f"{seconds // 60} minutes"
    return f"{seconds} secondes"


def verification_email(settings: Settings, raw: str) -> EmailContent:
    """Construire le message commun à l'inscription et au renvoi de confirmation.

    L'origine vient uniquement de la configuration validée, jamais de Host ou d'un
    paramètre du client. Le secret est dans le fragment de l'URL, que le navigateur
    ne transmet pas au serveur lors du GET ouvrant la page.
    """
    return EmailContent(
        subject="Confirmez votre email Crin Serein",
        heading="Bienvenue chez Crin Serein.",
        preview="Confirmez votre adresse pour commencer votre carnet de soins.",
        paragraphs=(
            "Le suivi de vos chevaux commence ici.",
            "Confirmez votre adresse email, puis choisissez votre mot de passe "
            "pour finaliser la création de votre compte.",
        ),
        action=EmailAction(
            "Confirmer mon adresse email",
            f"{settings.public_web_url}/verifier-email#token={raw}",
        ),
        expires_in=email_duration(settings.verification_token_seconds),
        notice="Si vous n'avez pas demandé la création de ce compte, ignorez cet email.",
    )


def email_transport_enabled(request: Request, settings: Settings) -> bool:
    """Partager la disponibilité configurée entre l'écran initial et les demandes de lien.

    Le refus est indépendant de l'existence du compte. Les tests peuvent injecter
    leur propre boîte même en mode disabled ; cette exception concerne seulement
    une injection explicite à la création de l'application.
    """
    return settings.email_mode != "disabled" or bool(request.app.state.email_sender_injected)


def require_email_transport(request: Request, settings: Settings) -> None:
    """Refuser un envoi désactivé avant de modifier le compte ou ses preuves."""
    if not email_transport_enabled(request, settings):
        raise auth_error(
            503, "email_unavailable", "Le service email est momentanément indisponible."
        )


def queue_email(
    request: Request, tasks: BackgroundTasks, recipient: str, content: EmailContent
) -> None:
    """Planifier une remise après réponse avec le transport attaché à l'application.

    Les parcours appellent cette fonction après leur commit : un lien envoyé doit
    déjà exister en base. BackgroundTasks découple la latence SMTP de la réponse
    publique ; il ne garantit ni persistance de la tâche ni livraison de l'email.
    """
    # Le même contenu alimente les versions texte et HTML ; le transport lui ajoute
    # le logo inline. Aucun corps de message n'est conservé dans une file durable.
    tasks.add_task(
        deliver_email, cast(EmailSender, request.app.state.email_sender), recipient, content
    )


def existing_account_email(settings: Settings) -> EmailContent:
    """Composer l'information destinée à une adresse déjà inscrite, sans changer son compte."""
    return EmailContent(
        subject="Vous avez déjà un compte Crin Serein",
        heading="Votre compte existe déjà.",
        preview="Connectez-vous pour retrouver votre carnet de soins.",
        paragraphs=(
            "Une inscription a été demandée avec cette adresse email, "
            "mais un compte Crin Serein l'utilise déjà.",
            "Pour retrouver votre carnet, connectez-vous avec votre mot de passe habituel.",
            "Si vous l'avez oublié, utilisez « Mot de passe oublié » sur la page de connexion.",
        ),
        action=EmailAction("Me connecter", f"{settings.public_web_url}/connexion"),
        notice="Si vous n'avez pas demandé cette inscription, ignorez cet email. "
        "Votre compte et votre mot de passe restent inchangés.",
    )


def password_reset_email(settings: Settings, raw: str) -> EmailContent:
    """Construire le lien de récupération depuis l'origine canonique et la durée validée."""
    return EmailContent(
        subject="Réinitialisez votre mot de passe Crin Serein",
        heading="Réinitialisez votre mot de passe.",
        preview="Choisissez un nouveau mot de passe pour retrouver votre compte.",
        paragraphs=(
            "Vous avez demandé à réinitialiser votre mot de passe.",
            "Utilisez le bouton ci-dessous pour choisir un nouveau mot de passe. "
            "Toutes vos connexions seront fermées après cette modification.",
        ),
        action=EmailAction(
            "Choisir un nouveau mot de passe",
            f"{settings.public_web_url}/reinitialiser-mot-de-passe#token={raw}",
        ),
        expires_in=email_duration(settings.reset_token_seconds),
        notice="Si vous n'avez rien demandé, ignorez cet email : "
        "votre mot de passe reste inchangé.",
    )


def password_reset_confirmation_email(settings: Settings) -> EmailContent:
    """Notifier le changement confirmé sans inclure de preuve ni ouvrir une session."""
    return EmailContent(
        subject="Votre mot de passe Crin Serein a été modifié",
        heading="Votre mot de passe est modifié.",
        preview="Votre compte utilise désormais votre nouveau mot de passe.",
        paragraphs=(
            "Votre mot de passe a été modifié et toutes vos sessions ont été fermées.",
            "Vous pouvez maintenant vous reconnecter avec votre nouveau mot de passe.",
        ),
        action=EmailAction("Me connecter", f"{settings.public_web_url}/connexion"),
        notice="Si vous n'avez pas demandé cette modification, demandez immédiatement "
        "une nouvelle récupération depuis Crin Serein.",
    )
