"""Préparer TLS puis lancer les migrations ou le serveur privé sur Railway.

La CA voyage en base64 dans les variables, puis devient un fichier temporaire
dans chaque conteneur. La précommande emploie le rôle de migration ; le processus
HTTP est relancé sans ses identifiants et n'emploie que le rôle API limité.

Le choix entre préparation du schéma et service HTTP détermine les variables conservées
dans le processus final. Le certificat matérialisé permet verify-full ; son nom de
serveur doit rester cohérent avec le domaine privé du service PostgreSQL.
"""

import argparse
import base64
import binascii
import os
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path


def runtime_environment(source: dict[str, str], *, migrate: bool = False) -> dict[str, str]:
    """Construire un environnement distinct sans transmettre les secrets du rôle DDL à HTTP."""
    environment = dict(source)
    if migrate:
        environment["POSTGRES_USER"] = environment.pop("POSTGRES_MIGRATION_USER")
        environment["POSTGRES_PASSWORD"] = environment.pop("POSTGRES_MIGRATION_PASSWORD")
    for key in tuple(environment):
        if key.startswith("POSTGRES_MIGRATION_") or key.startswith("POSTGRES_ADMIN_"):
            environment.pop(key)
    environment.pop("POSTGRES_PASSWORD_FILE", None)
    return environment


def certificate_file(environment: dict[str, str], directory: Path) -> Path:
    """Décoder uniquement un certificat public, en refusant une valeur absente ou invalide."""
    encoded = environment.pop("POSTGRES_CA_CERT_B64")
    certificate = base64.b64decode(encoded, validate=True).decode("ascii")
    ssl.PEM_cert_to_DER_cert(certificate)
    path = directory / "postgres-ca.crt"
    path.write_bytes(certificate.encode("ascii"))
    path.chmod(0o600)
    return path


def main() -> None:
    """Faire échouer le déploiement sur une migration refusée ou un paramètre incohérent."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("migrate", "serve", "reset-demo"))
    arguments = parser.parse_args()
    try:
        environment = runtime_environment(dict(os.environ), migrate=arguments.command == "migrate")
        # Le fichier doit exister aussi après execve. Railway supprime le système
        # éphémère du conteneur à son arrêt ; aucun certificat n'est copié dans l'image.
        directory = Path(tempfile.mkdtemp(prefix="crin-serein-tls-"))
        environment["POSTGRES_SSLROOTCERT"] = str(certificate_file(environment, directory))
        if arguments.command != "serve":
            try:
                subprocess.run(
                    [sys.executable, "-m", "alembic", "upgrade", "head"]
                    if arguments.command == "migrate"
                    else [sys.executable, "scripts/reset_demo.py"],
                    env=environment,
                    check=True,
                )
            finally:
                (directory / "postgres-ca.crt").unlink(missing_ok=True)
                directory.rmdir()
        else:
            port = int(environment.get("PORT", "8000"))
            if not 1 <= port <= 65535:
                raise ValueError("Port HTTP invalide")
            # Une socket duale explicite accepte les deux familles d'adresses.
            # L'adresse cliente vient exclusivement du relais authentifié dans main.py.
            os.execve(
                sys.executable,
                [
                    sys.executable,
                    "scripts/serve_railway.py",
                ],
                environment,
            )
    except (
        KeyError,
        ValueError,
        UnicodeError,
        binascii.Error,
        OSError,
        subprocess.CalledProcessError,
    ) as error:
        print(f"Démarrage Railway refusé ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
