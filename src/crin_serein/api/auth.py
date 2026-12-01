"""Orchestrer les formulaires publics et les accès au compte via les routes /auth.

Les dépendances valident le contexte CSRF ou la session ; les schémas valident
les corps JSON. Chaque route applique ses quotas, appelle les services, puis
confirme les changements cohérents dans une transaction. Les demandes d'email
ont une réponse générique pour ne pas révéler les comptes. Le transport est lancé
après commit et après la réponse ; aucun secret de session n'est renvoyé en JSON.

Les liens reçus par email sont des preuves à usage contrôlé, consommées par un POST
explicite. Les compteurs de tentatives restent indépendants de la transaction métier :
annuler une inscription ou une connexion ne restitue pas son quota.
"""

from typing import cast

from fastapi import APIRouter, BackgroundTasks, Request, Response
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError

from crin_serein.auth.dependencies import AuthSettings, CsrfSession, CurrentUser, Database
from crin_serein.auth.email_templates import EmailAction, EmailContent
from crin_serein.auth.emails import EmailSender, deliver_email
from crin_serein.auth.models import User
from crin_serein.auth.schemas import (
    AuthView,
    CsrfView,
    EmailInput,
    ErrorView,
    LoginInput,
    MessageView,
    RegisterInput,
    SetPasswordInput,
)
from crin_serein.auth.security import (
    dummy_password_hash,
    hash_password,
    now_utc,
    password_hasher,
    password_processing,
    validate_new_password,
    verify_password,
)
from crin_serein.auth.services import (
    auth_error,
    auth_view,
    consume_token,
    create_session,
    find_session,
    issue_token,
    limit_ip,
    rate_allowed,
    revoke_account_access,
)
from crin_serein.db.session import get_rate_limit_engine
from crin_serein.demo.access import DEMO_EMAIL
from crin_serein.terms.schemas import RegistrationConfirmationInput
from crin_serein.terms.services import record_acceptance

router = APIRouter(
    prefix="/auth",
    tags=["Authentification"],
    # Le gestionnaire global masque les entrées sensibles : documenter cette enveloppe réelle.
    responses={
        400: {"model": ErrorView, "description": "Lien invalide, expiré ou consommé"},
        401: {"model": ErrorView, "description": "Identifiants ou session refusés"},
        403: {"model": ErrorView, "description": "Protection CSRF refusée"},
        415: {"model": ErrorView, "description": "Corps JSON requis"},
        422: {
            "model": ErrorView,
            "description": "Champs ou mot de passe refusés, sans leur valeur",
        },
        429: {
            "model": ErrorView,
            "description": "Trop de tentatives",
            "headers": {
                "Retry-After": {"schema": {"type": "integer"}, "description": "Délai en secondes"}
            },
        },
        503: {"model": ErrorView, "description": "Service ou transport email indisponible"},
    },
)
# Ce texte identique couvre création, doublon, adresse inconnue et limitation par
# email. Le navigateur peut confirmer une demande, pas l'existence d'un compte ni
# la livraison effective du message par un fournisseur externe.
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


def verification_email(settings: AuthSettings, raw: str) -> EmailContent:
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


def require_email_transport(request: Request, settings: AuthSettings) -> None:
    """Refuser le parcours avant mutation lorsque l'email ne peut pas être utilisé.

    Le refus est indépendant de l'existence du compte. Les tests peuvent injecter
    leur propre boîte même en mode disabled ; cette exception concerne seulement
    une injection explicite à la création de l'application.
    """
    if settings.email_mode == "disabled" and not request.app.state.email_sender_injected:
        raise auth_error(
            503, "email_unavailable", "Le service email est momentanément indisponible."
        )


def queue_email(
    request: Request, tasks: BackgroundTasks, recipient: str, content: EmailContent
) -> None:
    """Planifier une remise après réponse avec le transport attaché à l'application.

    Les routes appellent cette fonction après leur commit : un lien envoyé doit
    déjà exister en base. BackgroundTasks découple la latence SMTP de la réponse
    publique ; il ne garantit ni persistance de la tâche ni livraison de l'email.
    """
    # Le même contenu alimente les versions texte et HTML ; le transport lui ajoute
    # le logo inline. Aucun corps de message n'est conservé dans une file durable.
    tasks.add_task(
        deliver_email, cast(EmailSender, request.app.state.email_sender), recipient, content
    )


@router.get("/csrf", response_model=CsrfView)
def csrf(
    request: Request, response: Response, database: Database, settings: AuthSettings
) -> CsrfView:
    """Fournir le jeton CSRF du cookie courant ou créer un contexte anonyme.

    Cette lecture prépare les formulaires avant toute connexion. Une session
    valable est réutilisée sans prolonger son inactivité ; sinon un cookie anonyme
    est créé. Aucun compte, aucune identité et aucun accès privé ne sont accordés.
    """
    now = now_utc()
    limit_ip(request, "csrf", 60, 60, now)
    current = find_session(database, request.cookies.get(settings.auth_cookie_name), now)
    if current is None:
        current = create_session(database, settings, response, now)
        database.commit()
    return CsrfView(csrf_token=current.csrf_token)


@router.post("/register", response_model=MessageView, status_code=202)
def register(
    payload: RegisterInput,
    request: Request,
    tasks: BackgroundTasks,
    database: Database,
    settings: AuthSettings,
    csrf_session: CsrfSession,
) -> MessageView:
    """Créer un compte en attente, ou traiter un doublon avec la même réponse 202.

    La dépendance csrf_session est exigée même sans lecture directe de son objet.
    Le quota d'email est partagé avec le renvoi de vérification. L'insertion SQL
    gère l'unicité concurrente et ne modifie jamais un compte déjà présent. Le
    détenteur d'un email reçoit soit une confirmation, soit une invitation à se
    connecter ; le client ne voit aucune distinction entre ces situations.
    Le compte nouveau n'a aucun mot de passe : son choix attend la preuve de
    possession du lien email et n'est effectué qu'une fois dans la confirmation.
    """
    now = now_utc()
    limit_ip(request, "register", 10, 3600, now)
    require_email_transport(request, settings)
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
        content = EmailContent(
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
    # Le message est planifié seulement après la confirmation du compte et du lien.
    # Une réponse 202 annonce l'acceptation de la demande, pas une connexion ouverte.
    database.commit()
    queue_email(request, tasks, payload.email, content)
    return MessageView(message=EMAIL_MESSAGE)


@router.post("/email-verification/request", response_model=MessageView, status_code=202)
def request_verification(
    payload: EmailInput,
    request: Request,
    tasks: BackgroundTasks,
    database: Database,
    settings: AuthSettings,
    csrf_session: CsrfSession,
) -> MessageView:
    """Accepter une demande de renvoi sans révéler l'état de l'adresse.

    Seul un compte actif encore en attente reçoit un lien. Le quota par adresse
    est partagé avec l'inscription et son dépassement conserve le même 202 ;
    le quota IP donne un 429 public indépendant de l'existence d'un compte.
    """
    now = now_utc()
    limit_ip(request, "verification", 10, 3600, now)
    require_email_transport(request, settings)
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


@router.post("/email-verification/confirm", response_model=MessageView)
def confirm_email(
    payload: RegistrationConfirmationInput,
    request: Request,
    database: Database,
    settings: AuthSettings,
    csrf_session: CsrfSession,
) -> MessageView:
    """Vérifier l'email et enregistrer le mot de passe choisi par son détenteur.

    Le compte en attente n'a pas encore de mot de passe : seul le détenteur de
    la boîte choisit la valeur finale, sans répéter une saisie préalable inutile.
    Un ancien compte en attente garde le même parcours et sa valeur est remplacée.
    Le lien consommé, le mot de passe, la date de vérification et l'invalidation
    des anciens accès sont confirmés ensemble. Le succès demande une connexion
    explicite et ne transforme pas la session anonyme en session authentifiée.
    """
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


@router.post("/login", response_model=AuthView)
def login(
    payload: LoginInput,
    request: Request,
    response: Response,
    database: Database,
    settings: AuthSettings,
    csrf_session: CsrfSession,
) -> AuthView:
    """Autoriser un compte actif et vérifié, puis remplacer son contexte de session.

    Toutes les tentatives alimentent les quotas IP et email. Une adresse absente
    ou un compte en attente passe par Argon2 avec une empreinte fictive. Sans mot
    de passe final, l'existence d'un compte en attente ne peut être prouvée : il
    reçoit donc le même refus public. Le succès renouvelle les secrets et expose
    seulement la vue publique, après révocation du cookie précédent.
    """
    now = now_utc()
    limit_ip(request, "login", 30, 900, now)
    # Le compte démo est partagé : son quota email ne doit pas bloquer tous les
    # visiteurs après dix essais. Le quota par adresse IP reste toujours actif.
    if not settings.demo_mode and not rate_allowed(
        get_rate_limit_engine(request), "login:email", payload.email, 10, 900, now
    ):
        raise auth_error(429, "rate_limited", "Trop de tentatives. Réessayez plus tard.", 900)
    failure = auth_error(401, "invalid_credentials", "Adresse email ou mot de passe incorrect.")
    # Réserver avant la lecture du compte garde le refus de capacité
    # indépendant de l'existence de l'adresse. Les quotas sont déjà confirmés.
    with password_processing():
        # Une lecture MVCC sans verrou n'attend pas un export ni un envoi SMTP.
        # La preuve sera recontrôlée sous verrou après libération de la capacité.
        user = database.scalar(select(User).where(User.email == payload.email))
        # Une empreinte provisoire d'un ancien compte en attente reste inutilisable.
        encoded = (
            user.password_hash
            if user is not None
            and user.email_verified_at is not None
            and user.password_hash is not None
            else dummy_password_hash
        )
        valid = verify_password(payload.password.get_secret_value(), encoded)
        if (
            not valid
            or (settings.demo_mode and payload.email != DEMO_EMAIL)
            or user is None
            or not user.is_active
            or user.email_verified_at is None
            or user.password_hash is None
        ):
            raise failure
        user_id = user.id
        # Faire évoluer les paramètres au succès, dans la même réservation Argon2.
        replacement_hash = (
            hash_password(payload.password.get_secret_value())
            if password_hasher.check_needs_rehash(encoded)
            else None
        )

    try:
        # NOWAIT ne laisse pas non plus s'accumuler des connexions SQL et threads
        # derrière le même compte. Ce refus n'arrive qu'après preuve du mot de passe.
        user = database.scalar(
            select(User)
            .where(User.id == user_id)
            .execution_options(populate_existing=True)
            .with_for_update(nowait=True)
        )
    except OperationalError as error:
        if getattr(error.orig, "sqlstate", None) != "55P03":
            raise
        database.rollback()
        raise auth_error(
            503, "account_busy", "Une opération est en cours sur ce compte. Réessayez.", 1
        ) from None
    # Le compte peut avoir changé pendant Argon2 : une récupération, une fermeture
    # ou un changement d'email ne doit jamais être annulé par une preuve devenue ancienne.
    if (
        user is None
        or user.email != payload.email
        or not user.is_active
        or user.email_verified_at is None
        or user.password_hash != encoded
    ):
        raise failure
    if replacement_hash is not None:
        user.password_hash = replacement_hash
    current = create_session(
        database, settings, response, now_utc(), user, payload.remember_me, csrf_session
    )
    database.commit()
    return auth_view(user, current, database)


@router.get("/me", response_model=AuthView)
def me(request: Request, database: Database, user: CurrentUser) -> AuthView:
    """Restaurer l'identité à partir du cookie envoyé automatiquement par le navigateur.

    CurrentUser a déjà contrôlé le compte et confirmé sa dernière activité.
    L'objet de session attaché à request.state permet de retourner ses échéances
    actualisées sans exposer son empreinte ou le secret HttpOnly.
    """
    return auth_view(user, request.state.auth_session, database)


@router.post("/logout", status_code=204)
def logout(
    response: Response, database: Database, settings: AuthSettings, csrf_session: CsrfSession
) -> None:
    """Fermer la session de ce navigateur et retirer son cookie après confirmation.

    La révocation en base empêche de réutiliser une copie du cookie. Les autres
    sessions du compte restent ouvertes. La suppression reprend le nom et les
    attributs de création ; le 204 confirme la réussite sans corps JSON.
    """
    csrf_session.revoked_at = now_utc()
    database.commit()
    response.delete_cookie(
        settings.auth_cookie_name,
        path="/",
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="lax",
    )


@router.post("/password-reset/request", response_model=MessageView, status_code=202)
def request_reset(
    payload: EmailInput,
    request: Request,
    tasks: BackgroundTasks,
    database: Database,
    settings: AuthSettings,
    csrf_session: CsrfSession,
) -> MessageView:
    """Accepter une récupération publique sans modifier l'accès existant au compte.

    Seul un compte actif et vérifié reçoit un lien. Adresse absente, compte en
    attente, compte inactif et quota d'email dépassé produisent tous le même 202.
    Une simple demande ne change aucun mot de passe et ne ferme aucune session ;
    cette fermeture attend la confirmation par le détenteur du lien.
    """
    now = now_utc()
    limit_ip(request, "reset-request", 10, 3600, now)
    require_email_transport(request, settings)
    allowed = rate_allowed(
        get_rate_limit_engine(request), "reset:email", payload.email, 3, 3600, now
    )
    user = database.scalar(select(User).where(User.email == payload.email).with_for_update())
    if allowed and user is not None and user.is_active and user.email_verified_at is not None:
        raw = issue_token(database, user, "reset_password", settings.reset_token_seconds, now)
        database.commit()
        queue_email(
            request,
            tasks,
            user.email,
            EmailContent(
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
            ),
        )
    return MessageView(message=EMAIL_MESSAGE)


@router.post("/password-reset/confirm", response_model=MessageView)
def confirm_reset(
    payload: SetPasswordInput,
    request: Request,
    tasks: BackgroundTasks,
    database: Database,
    settings: AuthSettings,
    csrf_session: CsrfSession,
) -> MessageView:
    """Remplacer le mot de passe et fermer tous les accès du compte en une transaction.

    La consommation verrouille le compte et vérifie l'usage du lien. Le contrôle
    supplémentaire de l'email évite un mot de passe lié au compte. Le commit
    confirme ensemble la nouvelle empreinte et la révocation de toutes les
    sessions et de tous les liens ; une notification sans secret est ensuite
    planifiée. Aucune connexion automatique n'est créée par la récupération.
    """
    now = now_utc()
    limit_ip(request, "consume-token", 30, 900, now)
    require_email_transport(request, settings)
    user = consume_token(database, payload.token.get_secret_value(), "reset_password", now)
    if user.email_verified_at is None:
        raise auth_error(
            400, "invalid_token", "Ce lien est invalide ou a expiré. Demandez un nouveau lien."
        )
    # Comme pour la vérification, un refus de politique à ce stade fait annuler
    # toute la transaction, y compris l'utilisation préparée du lien de récupération.
    try:
        password = validate_new_password(payload.password.get_secret_value(), user.email)
    except ValueError:
        raise auth_error(
            422,
            "weak_password",
            "Choisissez un mot de passe moins courant, sans votre adresse email.",
        ) from None
    user.password_hash = hash_password(password)
    revoke_account_access(database, user, now)
    database.commit()
    queue_email(
        request,
        tasks,
        user.email,
        EmailContent(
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
        ),
    )
    return MessageView(
        message="Votre mot de passe est modifié. Connectez-vous avec le nouveau mot de passe."
    )
