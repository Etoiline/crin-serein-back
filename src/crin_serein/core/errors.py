"""Enregistrer les refus publics et le masquage des erreurs de l'API.

Les valeurs saisies, requêtes SQL et détails techniques ne sont pas sérialisés.
Le classement des chemins conserve les contrats propres à chaque domaine ; ce module
ne gère ni authentification ni transaction. L'installation est explicite par application.
"""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from crin_serein.core.http_paths import is_care_path, is_private_path, is_reminder_path


async def public_http_error(request: Request, error: HTTPException) -> JSONResponse:
    """Uniformiser les refus privés et du catalogue, sans changer les routes de santé.

    Les routes d'authentification produisent des codes publics structurés ;
    un refus du framework, tel qu'une méthode incorrecte, reçoit un texte
    générique. Les en-têtes utiles, notamment Retry-After, sont conservés.
    """
    content: dict[str, object]
    if is_private_path(request.url.path):
        detail = (
            error.detail
            if isinstance(error.detail, dict)
            else {
                "code": "request_rejected",
                "message": "La demande a été refusée.",
            }
        )
        content = {"error": detail}
    else:
        content = {"detail": error.detail}
    return JSONResponse(status_code=error.status_code, content=content, headers=error.headers)


async def public_validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
    """Produire un 422 public sans sérialiser les valeurs de l'erreur Pydantic.

    error.errors peut contenir les entrées originales, même avec SecretStr.
    Seuls les noms de champs appartenant au contrat sont sélectionnés ; les
    mots de passe, liens, propriétés inconnues et détails des validateurs ne
    sont pas reproduits. OpenAPI annonce cette même enveloppe ErrorView.
    """
    if is_private_path(request.url.path):
        allowed = {
            "email",
            "password",
            "current_password",
            "display_name",
            "remember_me",
            "token",
            "terms_version_id",
            "accepted",
        }
        # Les erreurs métier ne recopient ni la saisie ni une propriété
        # inconnue. Un conflit de précision naît au niveau du modèle entier.
        care_request = is_care_path(request.url.path)
        reminder_request = is_reminder_path(request.url.path)
        if request.url.path.startswith("/admin/terms"):
            allowed = {
                "version",
                "content",
                "change_summary",
                "requires_acceptance",
                "revision",
                "terms_id",
                "limit",
                "offset",
            }
        elif reminder_request:
            allowed = {
                "horse_id",
                "reminder_id",
                "care_type_id",
                "due_date",
                "automatic",
                "frequency_interval",
                "frequency_unit",
                "offset",
                "limit",
                "month",
                "undated",
            }
        elif care_request:
            allowed = {
                "care_type_id",
                "care_date",
                "end_date",
                "professional",
                "product",
                "notes",
                "price",
                "horse_id",
                "care_id",
                "q",
                "offset",
                "limit",
                "year",
                "month",
            }
        elif request.url.path.startswith("/horses"):
            allowed = {
                "name",
                "birth_date",
                "birth_year",
                "sex",
                "breed",
                "notes",
                "photo",
                "horse_id",
                "q",
                "offset",
                "limit",
            }
        if request.method == "PUT" and (
            care_request or reminder_request or request.url.path.startswith("/horses")
        ):
            allowed.add("revision")
        fields = sorted(
            {
                str(item["loc"][-1])
                for item in error.errors()
                if item["loc"] and str(item["loc"][-1]) in allowed
            }
        )
        # Le même champ public désigne la révision du corps d'un PUT et celle de
        # l'en-tête d'un DELETE. Ne jamais renvoyer la valeur fautive au navigateur.
        if request.method == "DELETE" and any(
            item["loc"] == ("header", "X-Revision") for item in error.errors()
        ):
            fields = sorted(set(fields) | {"revision"})
        if (
            not care_request
            and not reminder_request
            and request.url.path.startswith("/horses")
            and any(item["loc"] == ("body",) for item in error.errors())
        ):
            fields = sorted(set(fields) | {"birth_date", "birth_year"})
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    # Chaque étape possède ses propres champs : l'inscription
                    # ne demande plus de mot de passe. Les noms ci-dessous
                    # guident la correction sans annoncer une règle hors contexte.
                    "message": "Vérifiez les informations saisies dans le formulaire.",
                    "fields": fields,
                }
            },
        )
    return JSONResponse(status_code=422, content={"detail": "Invalid request"})


async def public_database_error(request: Request, error: SQLAlchemyError) -> JSONResponse:
    """Transformer une panne SQLAlchemy en indisponibilité sans détail SQL.

    Une exception peut inclure requête, paramètres et secrets ; elle ne doit
    donc être ni convertie en texte ni intégrée au JSON retourné au navigateur.
    Le client reçoit un code de service indisponible et une réponse sans cache.
    """
    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "code": "service_unavailable",
                "message": "Le service est momentanément indisponible.",
            }
        },
        headers={"Cache-Control": "no-store"},
    )


def configure_exception_handlers(application: FastAPI) -> None:
    """Installer les trois contrats de refus sur cette seule instance FastAPI."""
    application.exception_handler(HTTPException)(public_http_error)
    application.exception_handler(RequestValidationError)(public_validation_error)
    application.exception_handler(SQLAlchemyError)(public_database_error)
