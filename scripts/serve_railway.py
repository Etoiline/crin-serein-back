"""Servir HTTP sur une socket explicitement commune aux réseaux IPv4 et IPv6.

Les domaines privés et les contrôles de santé peuvent utiliser des familles
différentes. asyncio force normalement IPV6_V6ONLY sur son écoute IPv6 ; fournir
une socket déjà liée conserve ici le double accès sans ouvrir deux serveurs.

La socket est créée avant Uvicorn, puis lui est transmise pour conserver le réglage de
double pile. Les limites de connexions du serveur complètent les budgets applicatifs des
corps HTTP, des conversions de photos et des calculs de mots de passe.
"""

import os
import socket

import uvicorn


def main() -> None:
    """Garder une seule réplique et déléguer l'arrêt propre à Uvicorn."""
    port = int(os.environ.get("PORT", "8000"))
    if not 1 <= port <= 65535:
        raise ValueError("Port HTTP invalide")
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        listener.bind(("::", port))
        listener.listen(2048)
        configuration = uvicorn.Config(
            "crin_serein.main:create_app",
            factory=True,
            host="::",
            port=port,
            proxy_headers=False,
            # Borner aussi les transports et les tâches sans corps HTTP en mémoire.
            limit_concurrency=64,
        )
        uvicorn.Server(configuration).run(sockets=[listener])


if __name__ == "__main__":
    main()
