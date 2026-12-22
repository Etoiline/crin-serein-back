"""Partager la description OpenAPI des refus d'authentification et de sécurité du compte.

Les deux routeurs utilisent les mêmes contrats sans importer un routeur l'un depuis
l'autre. Cette métadonnée décrit les réponses ; les contrôles effectifs restent dans
les dépendances et les services, et leur rendu dans core/errors.py.
"""

from typing import Any

from crin_serein.auth.schemas import ErrorView

# Reprendre le type de métadonnées attendu par APIRouter pour modèles, descriptions et en-têtes.
AUTH_RESPONSES: dict[int | str, dict[str, Any]] = {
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
    503: {"model": ErrorView, "description": "CGU, service ou transport email indisponible"},
}
