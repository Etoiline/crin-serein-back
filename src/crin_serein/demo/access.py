"""Restreindre la démo côté serveur, même lorsqu'une route est appelée directement.

La connexion, la lecture de session et la déconnexion restent disponibles pour le compte
partagé. Les parcours personnels et l'administration sont refusés à la frontière HTTP,
indépendamment des boutons visibles dans le build web.
"""

from fastapi import Request

from crin_serein.auth.dependencies import AuthSettings
from crin_serein.auth.services import auth_error

# Identifiants publics d'un compte synthétique, sans boîte email ni privilège admin.
# Le frontend de démo les affiche pour ouvrir le carnet fictif sur sa base dédiée.
# Voir docs/developpement.md pour examiner une alerte sur ces constantes.
# Leur usage se limite au compte de démo sur sa base dédiée.
DEMO_EMAIL = "demo@crinserein.etoiline.dev"
DEMO_PASSWORD = "Balade au pre fictif 2026!"


def require_demo_access(request: Request, settings: AuthSettings) -> None:
    """Garder les sessions et le carnet, puis fermer les parcours personnels et admin."""
    if not settings.demo_mode:
        return
    path = request.url.path.rstrip("/")
    account_route = path.startswith("/auth/") and (request.method, path) not in {
        ("GET", "/auth/csrf"),
        ("GET", "/auth/me"),
        ("POST", "/auth/login"),
        ("POST", "/auth/logout"),
    }
    if (
        account_route
        or path == "/admin"
        or path.startswith("/admin/")
        or (path.startswith("/terms") and request.method != "GET")
    ):
        raise auth_error(
            403,
            "demo_restricted",
            "Cette action est indisponible dans la démonstration. Utilisez le carnet fictif.",
        )
