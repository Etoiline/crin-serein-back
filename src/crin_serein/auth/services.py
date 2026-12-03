"""Fournir les opérations réutilisables des parcours d'authentification.

Les fonctions de session et de lien préparent les changements dans la transaction
SQLAlchemy fournie ; le parcours appelant décide quand la confirmer avec commit.
Une erreur laisse ainsi les changements de mot de passe, de lien et de révocation
être annulés ensemble. Seuls les compteurs ont une transaction indépendante, afin de compter
également les demandes qui se terminent par un refus.

Les routes et les services de parcours combinent ces primitives. Une modification
préparée ne constitue pas encore une confirmation de sauvegarde pour le navigateur.
"""

from datetime import datetime, timedelta

from fastapi import HTTPException, Request, Response
from sqlalchemy import Engine, case, delete, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from crin_serein.auth.models import (
    AccountToken,
    AuthRateLimit,
    AuthSession,
    EmailChangeRequest,
    User,
)
from crin_serein.auth.schemas import AuthView, UserView
from crin_serein.auth.security import TOKEN_PATTERN, as_utc, new_token, token_digest
from crin_serein.core.config import Settings
from crin_serein.db.session import get_rate_limit_engine


def auth_error(
    status: int, code: str, message: str, retry_after: int | None = None
) -> HTTPException:
    """Construire un refus HTTP que le gestionnaire global rendra sous « error ».

    code reste stable pour le frontend ; message ne contient ni identité ni secret.
    retry_after, lorsqu'il est fourni, ajoute l'en-tête standard de temporisation
    des limites de tentatives, exprimé en secondes.
    """
    return HTTPException(
        status_code=status,
        detail={"code": code, "message": message},
        headers={"Retry-After": str(retry_after)} if retry_after is not None else None,
    )


def rate_allowed(
    engine: Engine, scope: str, value: str, maximum: int, seconds: int, now: datetime
) -> bool:
    """Compter une demande dans une fenêtre fixe et dire si son quota est respecté.

    La clé sépare les actions et leurs critères (IP ou email). L'INSERT avec gestion
    de conflit crée ou incrémente un seul compteur en base ; RETURNING lit la valeur
    produite par cette écriture atomique. Même deux workers concurrents ne peuvent
    donc pas accepter chacun le dernier essai. Une fenêtre expirée repart à un.
    PostgreSQL est utilisé en service, SQLite uniquement dans les tests HTTP.
    """
    key = token_digest(f"{scope}:{value}")
    insert = postgres_insert if engine.dialect.name == "postgresql" else sqlite_insert
    expires = now + timedelta(seconds=seconds)
    statement = insert(AuthRateLimit).values(key=key, attempts=1, expires_at=expires)
    counted = statement.on_conflict_do_update(
        index_elements=[AuthRateLimit.key],
        set_={
            "attempts": case(
                (AuthRateLimit.expires_at <= now, 1), else_=AuthRateLimit.attempts + 1
            ),
            "expires_at": case(
                (AuthRateLimit.expires_at <= now, expires), else_=AuthRateLimit.expires_at
            ),
        },
    ).returning(AuthRateLimit.attempts)
    # La fenêtre garde sa borne initiale : chaque nouvelle demande ne prolonge pas
    # indéfiniment le blocage. L'empreinte évite l'email ou l'IP lisible dans la table,
    # mais ces valeurs devinables ne deviennent pas anonymes par simple hachage.
    # Une transaction autonome conserve le décompte même si le mot de passe est
    # faux ou si la transaction principale annule plus tard ses changements.
    # L'appelant fournit le pool réservé aux quotas : conserver leur commit
    # indépendant ne doit jamais attendre une deuxième connexion du pool métier.
    # L'UPSERT réinitialise lui-même une fenêtre expirée ; la purge globale est
    # confiée à la maintenance pour ne pas parcourir la table à chaque tentative.
    with Session(engine) as counters:
        attempts = counters.execute(counted).scalar_one()
        counters.commit()
    return attempts <= maximum


def limit_ip(request: Request, action: str, maximum: int, seconds: int, now: datetime) -> None:
    """Appliquer le quota public d'une action à l'adresse connue du serveur ASGI.

    request.client dépend du serveur et de sa configuration des proxies approuvés.
    Lire directement X-Forwarded-For permettrait au client de choisir sa clé.
    Le délai de refus annoncé est la durée entière de la fenêtre, sans exposer
    l'état d'un compteur particulier ni l'existence d'un compte.
    """
    address = request.client.host if request.client else "unknown"
    if not rate_allowed(
        get_rate_limit_engine(request), f"{action}:ip", address, maximum, seconds, now
    ):
        raise auth_error(429, "rate_limited", "Trop de tentatives. Réessayez plus tard.", seconds)


def is_session_valid(current: AuthSession, now: datetime) -> bool:
    """Partager les bornes de validité entre les lectures CSRF et l'identification privée."""
    return (
        current.revoked_at is None
        and as_utc(current.expires_at) > now
        and as_utc(current.last_seen_at) + timedelta(seconds=current.idle_seconds) > now
    )


def find_session(database: Session, raw_token: str | None, now: datetime) -> AuthSession | None:
    """Retrouver une session encore valable à partir du secret porté par le cookie.

    Un format incorrect, une empreinte inconnue, une révocation ou l'atteinte de
    l'une des deux échéances donnent tous None. À l'instant exact de la limite,
    la session est déjà expirée. Cette lecture ne renouvelle aucune durée et ne
    garantit pas encore qu'un compte actif et vérifié est associé à la session.
    """
    if raw_token is None or not TOKEN_PATTERN.fullmatch(raw_token):
        return None
    current = database.scalar(
        select(AuthSession).where(AuthSession.token_hash == token_digest(raw_token))
    )
    if current is None or not is_session_valid(current, now):
        return None
    return current


def create_session(
    database: Session,
    settings: Settings,
    response: Response,
    now: datetime,
    user: User | None = None,
    remember_me: bool = False,
    previous: AuthSession | None = None,
    absolute_expires_at: datetime | None = None,
) -> AuthSession:
    """Préparer une nouvelle session et son cookie, puis laisser l'appelant confirmer.

    À la connexion, previous est révoquée et les secrets de session et CSRF sont
    renouvelés pour éviter la fixation d'un identifiant anonyme. Sans user, seul
    un contexte CSRF de courte durée est créé. Les durées dépendent du mode choisi
    et sont enregistrées dans la ligne. Le cookie est ajouté à la réponse, mais
    le parcours doit réussir son commit avant de retourner une réponse de succès.
    absolute_expires_at plafonne une rotation privée à l'échéance d'origine,
    pour qu'un changement de coordonnées n'allonge pas la connexion existante.
    """
    if previous is not None:
        previous.revoked_at = now
    # Purger seulement les lignes révoquées ou expirées en durée absolue. Le mode
    # « fetch » synchronise les objets SQLAlchemy avec les lignes touchées par SQL,
    # sans comparer en Python les fuseaux que SQLite peut restituer différemment.
    database.execute(
        delete(AuthSession)
        .execution_options(synchronize_session="fetch")
        .where((AuthSession.expires_at <= now) | (AuthSession.revoked_at.is_not(None)))
    )
    if user is None:
        idle = absolute = settings.auth_anonymous_seconds
    elif remember_me:
        idle, absolute = (
            settings.auth_remember_idle_seconds,
            settings.auth_remember_absolute_seconds,
        )
    else:
        idle, absolute = settings.auth_idle_seconds, settings.auth_absolute_seconds
    expires = now + timedelta(seconds=absolute)
    if absolute_expires_at is not None:
        expires = min(expires, as_utc(absolute_expires_at))
    raw = new_token()
    current = AuthSession(
        user_id=user.id if user else None,
        token_hash=token_digest(raw),
        csrf_token=new_token(),
        remember_me=remember_me,
        idle_seconds=idle,
        created_at=now,
        last_seen_at=now,
        expires_at=expires,
    )
    database.add(current)
    # HttpOnly réserve le secret à l'envoi automatique du navigateur. SameSite=Lax
    # complète les contrôles CSRF. L'absence de Domain limite le cookie à cet hôte ;
    # avec HTTPS, Secure et Path=/ permettent le préfixe renforcé « __Host- ».
    # Max-Age n'est ajouté que pour « Rester connecté » ; les limites en base restent
    # obligatoires même si un navigateur conserve ou restaure un cookie plus longtemps.
    response.set_cookie(
        settings.auth_cookie_name,
        raw,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
        path="/",
        max_age=max(1, int((expires - now).total_seconds())) if remember_me else None,
    )
    return current


def auth_view(user: User, current: AuthSession, database: Session) -> AuthView:
    """Construire la vue publique d'un compte déjà autorisé et de sa session.

    UserView sélectionne explicitement les champs communicables. Le frontend
    reçoit le jeton CSRF et les échéances, jamais le secret du cookie. L'échéance
    d'inactivité affichée est plafonnée à la borne absolue ; ces dates informent
    l'interface, tandis que chaque contrôle d'accès reste effectué par le serveur.
    """
    from crin_serein.terms.services import acceptance_required

    return AuthView(
        user=UserView.model_validate(user),
        csrf_token=current.csrf_token,
        expires_at=as_utc(current.expires_at),
        idle_expires_at=min(
            as_utc(current.expires_at),
            as_utc(current.last_seen_at) + timedelta(seconds=current.idle_seconds),
        ),
        terms_acceptance_required=acceptance_required(database, user.id),
    )


def issue_token(database: Session, user: User, purpose: str, seconds: int, now: datetime) -> str:
    """Préparer un lien d'un usage donné et retourner sa valeur destinée à l'email.

    Seule l'empreinte est ajoutée en base. Les liens expirés sont purgés, mais un
    renvoi laisse fonctionner les liens précédents encore valables : un tiers ne
    peut pas les invalider à répétition par une simple demande publique. Le succès
    du parcours invalidera ensuite tous les liens restants du compte.
    """
    database.execute(
        delete(AccountToken)
        .execution_options(synchronize_session="fetch")
        .where(AccountToken.expires_at <= now)
    )
    raw = new_token()
    database.add(
        AccountToken(
            user_id=user.id,
            purpose=purpose,
            token_hash=token_digest(raw),
            created_at=now,
            expires_at=now + timedelta(seconds=seconds),
        )
    )
    return raw


def consume_token(database: Session, raw: str, purpose: str, now: datetime) -> User:
    """Réserver l'usage d'un lien et retourner le compte verrouillé dans la transaction.

    L'empreinte et l'usage doivent correspondre. Le verrou du compte sérialise les
    confirmations et connexions concurrentes ; l'UPDATE conditionnel contrôle que
    le lien n'est ni utilisé ni expiré et ne peut réussir qu'une fois. Le commit
    appartient au parcours appelant : si sa suite refuse le mot de passe, la consommation
    est annulée avec le reste. Tous les liens inutilisables ont le même refus.
    """
    digest = token_digest(raw)
    token = database.scalar(
        select(AccountToken).where(
            AccountToken.token_hash == digest, AccountToken.purpose == purpose
        )
    )
    failure = auth_error(
        400, "invalid_token", "Ce lien est invalide ou a expiré. Demandez un nouveau lien."
    )
    if token is None:
        raise failure
    # Toujours verrouiller le compte avant de consommer le lien, comme les autres
    # transitions de compte : ce même ordre évite des interblocages entre parcours.
    user = database.scalar(select(User).where(User.id == token.user_id).with_for_update())
    if user is None or not user.is_active:
        raise failure
    # RETURNING est vide si un appel précédent a déjà consommé le lien. Relire
    # seulement used_at en Python laisserait deux appels réussir après la même lecture.
    consumed = database.execute(
        update(AccountToken)
        .execution_options(synchronize_session="fetch")
        .where(
            AccountToken.id == token.id,
            AccountToken.purpose == purpose,
            AccountToken.used_at.is_(None),
            AccountToken.expires_at > now,
        )
        .values(used_at=now)
        .returning(AccountToken.id)
    ).scalar_one_or_none()
    if consumed is None:
        raise failure
    return user


def revoke_account_access(database: Session, user: User, now: datetime) -> None:
    """Invalider tous les accès du compte sans confirmer une transaction séparée.

    Le parcours change le mot de passe, vérifie l'email ou désactive le compte dans
    cette même transaction.
    Son commit rend ces opérations visibles ensemble : aucune ancienne session
    ou ancien lien ne doit rester utilisable après une récupération réussie.
    Les lignes déjà révoquées ou consommées gardent leur date initiale.
    Les changements d'adresse en attente sont aussi annulés : une récupération
    ou un changement de mot de passe invalide les anciennes preuves de boîtes.
    """
    database.execute(
        update(AuthSession)
        .execution_options(synchronize_session="fetch")
        .where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    database.execute(
        update(AccountToken)
        .execution_options(synchronize_session="fetch")
        .where(AccountToken.user_id == user.id, AccountToken.used_at.is_(None))
        .values(used_at=now)
    )
    database.execute(
        update(EmailChangeRequest)
        .execution_options(synchronize_session="fetch")
        .where(
            EmailChangeRequest.user_id == user.id,
            EmailChangeRequest.completed_at.is_(None),
            EmailChangeRequest.cancelled_at.is_(None),
        )
        .values(cancelled_at=now)
    )
