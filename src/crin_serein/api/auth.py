"""Exposer les contrats HTTP des formulaires publics et des sessions.

Les signatures conservent les contrôles CSRF, les schémas et les statuts publics.
Les services d'inscription, de session et de récupération coordonnent leurs quotas,
transactions et notifications ; ce routeur les appelle après résolution des dépendances.
"""

from fastapi import APIRouter, BackgroundTasks, Request, Response

from crin_serein.api.auth_responses import AUTH_RESPONSES
from crin_serein.auth import recovery_services, registration_services, session_services
from crin_serein.auth.dependencies import AuthSettings, CsrfSession, CurrentUser, Database
from crin_serein.auth.schemas import (
    AuthView,
    CsrfView,
    EmailInput,
    LoginInput,
    MessageView,
    RegisterInput,
    RegistrationStatus,
    SetPasswordInput,
)
from crin_serein.auth.services import auth_view
from crin_serein.terms.schemas import RegistrationConfirmationInput

router = APIRouter(
    prefix="/auth",
    tags=["Authentification"],
    # Le gestionnaire global masque les entrées sensibles : documenter cette enveloppe réelle.
    responses=AUTH_RESPONSES,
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
    return session_services.prepare_csrf(request, response, database, settings)


@router.get("/registration-status", response_model=RegistrationStatus)
def read_registration_status(
    request: Request, database: Database, settings: AuthSettings
) -> RegistrationStatus:
    """Vérifier les prérequis publics avant de demander une adresse au visiteur.

    Cette lecture ne crée pas de session et ne réserve aucun droit à s'inscrire.
    Les deux demandes de lien vérifient à nouveau les conditions côté serveur.
    """
    return registration_services.registration_status(request, database, settings)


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
    return registration_services.register_account(payload, request, tasks, database, settings)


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
    return registration_services.request_verification(payload, request, tasks, database, settings)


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
    return registration_services.confirm_email(payload, request, database)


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
    return session_services.login(payload, request, response, database, settings, csrf_session)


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
    session_services.logout(response, database, settings, csrf_session)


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
    return recovery_services.request_reset(payload, request, tasks, database, settings)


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
    return recovery_services.confirm_reset(payload, request, tasks, database, settings)
