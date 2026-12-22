"""Coordonner l'inscription, le renvoi de preuve et la confirmation du compte.

La frontière HTTP vérifie CSRF et les corps avant l'appel. Chaque parcours conserve
son ordre de quotas, de verrouillage et de commit. La confirmation enregistre ensemble
la preuve d'adresse, le mot de passe, l'accord CGU et la révocation des anciens accès.
"""

from fastapi import BackgroundTasks, Request
from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from crin_serein.auth.models import User
from crin_serein.auth.notifications import (
    EMAIL_MESSAGE,
    email_transport_enabled,
    existing_account_email,
    queue_email,
    require_email_transport,
    verification_email,
)
from crin_serein.auth.schemas import EmailInput, MessageView, RegisterInput, RegistrationStatus
from crin_serein.auth.security import hash_password, now_utc, validate_new_password
from crin_serein.auth.services import (
    auth_error,
    consume_token,
    issue_token,
    limit_ip,
    rate_allowed,
    revoke_account_access,
)
from crin_serein.core.config import Settings
from crin_serein.db.session import get_rate_limit_engine
from crin_serein.terms.models import TermsVersion
from crin_serein.terms.schemas import RegistrationConfirmationInput
from crin_serein.terms.services import record_acceptance


def has_published_terms(database: Session) -> bool:
    """Tester la présence d'une publication sans charger le texte ni accepter un brouillon."""
    return bool(database.scalar(select(exists().where(TermsVersion.published_at.is_not(None)))))


def registration_status(
    request: Request, database: Session, settings: Settings
) -> RegistrationStatus:
    """Informer le visiteur avant toute saisie, sans tester de destinataire ni envoyer d'email."""
    if not has_published_terms(database):
        return RegistrationStatus(status="terms_unavailable")
    if not email_transport_enabled(request, settings):
        return RegistrationStatus(status="email_unavailable")
    return RegistrationStatus(status="open")


def require_registration_open(request: Request, database: Session, settings: Settings) -> None:
    """Recontrôler chaque demande même si le navigateur a déjà affiché le formulaire.

    Le quota IP protège aussi les refus. La vérification précède le compteur lié
    à l'adresse, l'insertion du compte, la création du lien et l'envoi du message.
    La récupération du mot de passe des comptes existants reste indépendante.
    """
    if not has_published_terms(database):
        raise auth_error(503, "terms_unavailable", "Les CGU ne sont pas encore disponibles.")
    require_email_transport(request, settings)


def register_account(
    payload: RegisterInput,
    request: Request,
    tasks: BackgroundTasks,
    database: Session,
    settings: Settings,
) -> MessageView:
    """Préparer le compte ou son information de doublon, puis planifier l'email après commit."""
    now = now_utc()
    limit_ip(request, "register", 10, 3600, now)
    require_registration_open(request, database, settings)
    allowed = rate_allowed(
        get_rate_limit_engine(request), "verification:email", payload.email, 3, 3600, now
    )
    # Aucun travail Argon2 n'est nécessaire avant le choix d'un mot de passe.
    # Le middleware conserve le délai minimal public et l'envoi reste hors réponse ;
    # un quota d'email dépassé conserve la même acceptation générique.
    if not allowed:
        return MessageView(message=EMAIL_MESSAGE)
    insert = postgres_insert if database.get_bind().dialect.name == "postgresql" else sqlite_insert
    # « Ne rien faire en cas de conflit » préserve notamment le mot de passe et le
    # nom déjà enregistrés. Le verrou pris ensuite coordonne les transitions sur
    # le compte obtenu, qu'il soit nouveau ou créé par une autre requête.
    database.execute(
        insert(User)
        .values(
            email=payload.email,
            display_name=payload.display_name,
            password_hash=None,
            is_active=True,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=[User.email])
    )
    user = database.scalar(select(User).where(User.email == payload.email).with_for_update())
    assert user is not None
    if user.email_verified_at is None and user.is_active:
        raw = issue_token(database, user, "verify_email", settings.verification_token_seconds, now)
        content = verification_email(settings, raw)
    else:
        content = existing_account_email(settings)
    # Le message est planifié seulement après la confirmation du compte et du lien.
    # Une réponse 202 annonce l'acceptation de la demande, pas une connexion ouverte.
    database.commit()
    queue_email(request, tasks, payload.email, content)
    return MessageView(message=EMAIL_MESSAGE)


def request_verification(
    payload: EmailInput,
    request: Request,
    tasks: BackgroundTasks,
    database: Session,
    settings: Settings,
) -> MessageView:
    """Réémettre une preuve si le compte et les quotas le permettent, avec un résultat générique."""
    now = now_utc()
    limit_ip(request, "verification", 10, 3600, now)
    require_registration_open(request, database, settings)
    allowed = rate_allowed(
        get_rate_limit_engine(request), "verification:email", payload.email, 3, 3600, now
    )
    user = database.scalar(select(User).where(User.email == payload.email).with_for_update())
    if allowed and user is not None and user.email_verified_at is None and user.is_active:
        raw = issue_token(database, user, "verify_email", settings.verification_token_seconds, now)
        database.commit()
        queue_email(
            request,
            tasks,
            user.email,
            verification_email(settings, raw),
        )
    return MessageView(message=EMAIL_MESSAGE)


def confirm_email(
    payload: RegistrationConfirmationInput, request: Request, database: Session
) -> MessageView:
    """Confirmer atomiquement l'adresse, le secret choisi et l'accord sur le texte présenté."""
    now = now_utc()
    limit_ip(request, "consume-token", 30, 900, now)
    user = consume_token(database, payload.token.get_secret_value(), "verify_email", now)
    if user.email_verified_at is not None:
        raise auth_error(
            400, "invalid_token", "Ce lien est invalide ou a expiré. Demandez un nouveau lien."
        )
    # Le schéma vérifie déjà la politique générale. L'email n'est connu qu'après
    # lecture du lien : ce second contrôle refuse un mot de passe qui le contient.
    # Un refus avant commit annule aussi la consommation préparée par consume_token.
    try:
        password = validate_new_password(payload.password.get_secret_value(), user.email)
    except ValueError:
        raise auth_error(
            422,
            "weak_password",
            "Choisissez un mot de passe moins courant, sans votre adresse email.",
        ) from None
    # L'accord, le lien et la vérification partagent le même commit. Un texte
    # remplacé depuis l'affichage du formulaire laisse le lien encore utilisable.
    record_acceptance(database, user, payload.terms_version_id, now, "registration")
    user.password_hash = hash_password(password)
    user.email_verified_at = now
    revoke_account_access(database, user, now)
    database.commit()
    return MessageView(message="Votre adresse email est vérifiée. Vous pouvez vous connecter.")
