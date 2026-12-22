"""Définir les contrats JSON d'entrée et de sortie des routes d'authentification.

Pydantic valide les requêtes avant leur exécution. SecretStr masque les mots de
passe et les liens dans les représentations Python ; seul get_secret_value permet
leur usage explicite. Les modèles de sortie sélectionnent les informations
publiques, indépendamment des colonnes présentes sur les objets SQLAlchemy.
Le gestionnaire de validation dans main.py retire aussi les valeurs des réponses.

Les données de connexion ne sont pas les données d'un compte administratif : une session
autorisée exige une identité vérifiée. Le choix du mot de passe intervient à la
confirmation de l'adresse, distinctement de la demande initiale d'inscription.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    SecretStr,
    field_validator,
)

from crin_serein.auth.security import TOKEN_PATTERN, normalize_password, validate_new_password

# Les clients reçoivent un rôle fermé ; aucune valeur issue d'un formulaire ne le fixe.
UserRole = Literal["admin", "user"]


class AuthInput(BaseModel):
    """Appliquer les protections communes à tous les formulaires JSON.

    extra=forbid rend une propriété inattendue visible comme erreur de contrat,
    au lieu de l'ignorer. hide_input_in_errors limite les valeurs dans les erreurs
    représentées en texte ; main.py nettoie séparément leur représentation JSON.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class EmailInput(AuthInput):
    """Valider l'adresse, puis obtenir l'identifiant unique utilisé par l'application.

    EmailStr contrôle la syntaxe et max_length borne la taille. La casse est
    unifiée après cette validation ; les alias « + » et les points sont conservés
    pour ne pas appliquer les règles particulières d'un fournisseur de messagerie.
    """

    email: EmailStr = Field(max_length=254)

    @field_validator("email", mode="after")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        """Retourner la même clé pour deux adresses ne différant que par leur casse.

        Ce choix applicatif sert aux recherches et aux compteurs par adresse ;
        la contrainte d'unicité SQL reste l'autorité en cas d'inscriptions concurrentes.
        """
        return value.casefold()


class RegistrationStatus(BaseModel):
    """Expliquer l'accès au formulaire sans exposer de compte ni de réglage SMTP."""

    status: Literal["open", "terms_unavailable", "email_unavailable"]


class RegisterInput(EmailInput):
    """Commencer l'inscription avec l'email et un nom d'affichage facultatif.

    Aucun mot de passe provisoire n'est demandé ou enregistré. Le détenteur du
    lien email choisira directement la valeur finale dans SetPasswordInput.
    Le nom n'est pas un identifiant d'accès et une saisie vide devient None.
    extra=forbid refuse aussi un ancien client envoyant encore un mot de passe,
    afin que le contrat publié ne collecte pas un secret qui ne serait pas utilisé.
    """

    display_name: str | None = Field(default=None, max_length=80)

    @field_validator("display_name")
    @classmethod
    def clean_display_name(cls, value: str | None) -> str | None:
        """Nettoyer les espaces du nom d'affichage avant création du compte en attente.

        Une valeur vide devient None. Les contrôles C0, tels qu'un retour à la
        ligne ou une tabulation, sont refusés dans ce libellé destiné à l'interface.
        """
        if value is None:
            return None
        value = value.strip()
        if any(ord(character) < 32 for character in value):
            raise ValueError("Le nom d'affichage contient un caractère de contrôle")
        return value or None


class LoginInput(EmailInput):
    """Décrire une tentative sans lui appliquer la politique de création actuelle.

    Une saisie courte doit produire le même refus d'identifiants qu'une autre
    saisie incorrecte. La borne haute limite le travail sur un corps excessif.
    remember_me est facultatif et désactivé en l'absence d'un choix explicite.
    """

    password: SecretStr = Field(min_length=1, max_length=128)
    remember_me: bool = False


class TokenInput(AuthInput):
    """Recevoir un secret de lien dans le corps d'un POST explicite.

    Le format est commun aux secrets aléatoires, mais leur usage est distingué
    en base : cette valeur ne devient jamais un cookie ni une identité connectée.
    """

    token: SecretStr = Field(min_length=43, max_length=43)

    @field_validator("token")
    @classmethod
    def check_token(cls, value: SecretStr) -> SecretStr:
        """Contrôler l'alphabet URL attendu après la vérification de longueur.

        Ce refus intervient avant la recherche de l'empreinte. L'erreur explique
        le type de problème sans reproduire le secret présent dans le formulaire.
        """
        if not TOKEN_PATTERN.fullmatch(value.get_secret_value()):
            raise ValueError("Le lien est invalide")
        return value


class SetPasswordInput(TokenInput):
    """Partager le formulaire de confirmation d'email et de récupération.

    Le détenteur du lien fournit lui-même le mot de passe final. La politique
    générale est vérifiée ici ; la route ajoute ensuite le contrôle lié à l'email,
    une fois le compte retrouvé et verrouillé à partir du lien.
    """

    password: SecretStr = Field(min_length=15, max_length=128)

    @field_validator("password")
    @classmethod
    def check_password(cls, value: SecretStr) -> SecretStr:
        """Conserver une valeur normalisée et masquée pour le traitement du parcours."""
        return SecretStr(validate_new_password(normalize_password(value.get_secret_value())))


class UserView(BaseModel):
    """Définir la liste explicite des informations du compte communicables au web.

    from_attributes permet de lire l'objet ORM, mais seules ces propriétés sont
    sérialisées. Les empreintes, l'état interne et les secrets ne peuvent pas
    apparaître accidentellement lors de l'ajout d'une colonne au modèle User.
    """

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    email: str
    display_name: str | None
    role: UserRole
    email_verified_at: datetime
    created_at: datetime


class PasswordChangeInput(AuthInput):
    """Exiger la réauthentification avant de remplacer le mot de passe du compte.

    Le secret actuel est seulement comparé à Argon2. Le nouveau respecte la même
    politique que la confirmation ; le contrôle lié à l'email attend le compte
    verrouillé. Les deux valeurs restent masquées dans les représentations Python.
    """

    current_password: SecretStr = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=15, max_length=128)

    @field_validator("password")
    @classmethod
    def check_password(cls, value: SecretStr) -> SecretStr:
        """Valider et normaliser le nouveau secret sans modifier les espaces saisis."""
        return SecretStr(validate_new_password(value.get_secret_value()))


class EmailChangeInput(EmailInput):
    """Recevoir une nouvelle adresse normalisée et le mot de passe actuel.

    Le compte et ses droits viennent exclusivement de la session, jamais du corps.
    Cette demande prépare les preuves des boîtes ; elle ne change pas encore l'email.
    """

    current_password: SecretStr = Field(min_length=1, max_length=128)


class EmailChangeView(BaseModel):
    """Décrire seulement la demande privée et l'avancement des deux confirmations.

    Aucune empreinte ni valeur de lien n'est retournée. Les boîtes reçoivent leurs
    secrets séparément ; le web peut afficher ce qui reste à confirmer et l'échéance.
    """

    new_email: str
    expires_at: datetime
    old_email_confirmed: bool
    new_email_confirmed: bool


class EmailChangeStatusView(BaseModel):
    """Distinguer une demande encore valable de l'absence de changement en attente."""

    pending: EmailChangeView | None


class AuthView(BaseModel):
    """Fournir l'identité autorisée et les informations utiles au cycle de session.

    expires_at est la borne absolue ; idle_expires_at tient compte de la dernière
    activité et ne la dépasse jamais. csrf_token sert aux écritures mais ne suffit
    pas pour accéder au compte sans le cookie HttpOnly associé.
    """

    user: UserView
    csrf_token: str
    expires_at: datetime
    idle_expires_at: datetime
    terms_acceptance_required: bool


class EmailChangeConfirmView(BaseModel):
    """Confirmer une preuve, ou retourner l'identité après le changement effectif.

    Avant la seconde preuve, pending décrit la demande et session reste None.
    Après le commit final, completed vaut True et la nouvelle session permet au
    web de publier la nouvelle adresse après nettoyage de ses anciens caches.
    """

    completed: bool
    pending: EmailChangeView | None
    session: AuthView | None


class CsrfView(BaseModel):
    """Retourner uniquement le jeton CSRF lié au cookie courant.

    Cette réponse ne contient aucune identité : une session anonyme peut aussi
    préparer l'inscription, la connexion et les demandes de liens par email.
    """

    csrf_token: str


class MessageView(BaseModel):
    """Décrire la confirmation publique d'une demande ou d'un parcours réussi.

    Les demandes d'envoi utilisent toutes le même texte générique. Les confirmations
    par lien peuvent annoncer leur réussite, puisqu'elles ont prouvé la possession
    du secret personnel correspondant.
    """

    message: str


class ErrorDetailView(BaseModel):
    """Limiter une erreur à un code, un texte public et éventuellement des champs.

    fields contient des noms de champs autorisés pour les erreurs de validation,
    jamais les valeurs saisies, la trace Python ou les paramètres d'une requête SQL.
    """

    code: str
    message: str
    fields: list[str] | None = None


class ErrorView(BaseModel):
    """Documenter l'enveloppe que les gestionnaires globaux retournent réellement.

    La même structure est annoncée pour les refus métier et les erreurs 422 ;
    le frontend n'a donc pas à interpréter le format brut des erreurs Pydantic.
    """

    error: ErrorDetailView
