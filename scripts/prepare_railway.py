"""Générer les variables et certificats d'une nouvelle démo Railway sans afficher les secrets.

Les trois fichiers .env sont à importer dans les services Postgres, Api et Web.
Le dossier de sortie doit être privé, ignoré par Git et encore inexistant. Aucune
connexion réseau n'est ouverte et aucun secret du développement n'est réutilisé.

Le domaine public et ses éventuels alias désignent le service Web. Seule l'API
les utilise pour vérifier les origines des requêtes. Le certificat PostgreSQL
reste lié au nom privé de la base, indépendamment du domaine public choisi.
"""

import argparse
import base64
import json
import re
import secrets
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from email_validator import EmailNotValidError, validate_email

from scripts.initialize_local import write_private_file


def _https_origin(value: str, option: str) -> str:
    """Reproduire la forme de l'en-tête Origin pour un domaine HTTPS de la démo.

    On vérifie toute la saisie avant de la recopier dans le fichier de variables.
    Une URL avec des identifiants, un chemin, un joker ou un retour à la ligne
    doit être corrigée explicitement. Le message indique uniquement l'option
    concernée pour éviter de réafficher un éventuel secret collé par erreur.
    """
    match = re.fullmatch(
        r"https://(?P<host>[a-z0-9.-]+)(?::(?P<port>[0-9]{1,5}))?/?",
        value,
        flags=re.ASCII | re.IGNORECASE,
    )
    if not match:
        raise ValueError(f"{option} exige une origine HTTPS comme https://demo.example.org")
    host = match["host"].lower()
    labels = host.split(".")
    # Railway expose le web sous un nom DNS. Refuser entre autres le nom privé
    # d'un service, les segments vides et les tirets aux extrémités d'un segment.
    if (
        len(host) > 253
        or len(labels) < 2
        or labels[-1].isdigit()
        or labels[-1] in {"internal", "localhost"}
        or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in labels)
    ):
        raise ValueError(f"{option} exige un nom de domaine public valide")
    # Le navigateur omet le port HTTPS par défaut et la barre finale. Garder
    # tout autre port car il distingue deux origines pour le contrôle CSRF.
    port = int(match["port"] or 443)
    if not 1 <= port <= 65535:
        raise ValueError(f"{option} exige un port compris entre 1 et 65535")
    return f"https://{host}" if port == 443 else f"https://{host}:{port}"


def prepare(
    directory: Path,
    database_host: str,
    support_email: str,
    public_web_url: str,
    allowed_web_origins: Sequence[str] = (),
) -> None:
    """Valider les coordonnées de l'instance avant de créer le dossier et ses clés."""
    if not re.fullmatch(r"[a-z0-9-]+\.railway\.internal", database_host):
        raise ValueError("Recopiez le domaine privé exact du service PostgreSQL Railway")
    try:
        support_email = validate_email(support_email, check_deliverability=False).normalized
    except EmailNotValidError:
        raise ValueError("--support-email exige une adresse de support valide") from None
    # Garder les mêmes adresses d'exemple exclues qu'au démarrage de l'API
    # en production, avant de générer les clés d'une instance inutilisable.
    if support_email.endswith(
        (".test", ".invalid", "@example.com", "@example.org", "@example.net")
    ):
        raise ValueError("Renseignez une véritable adresse de support avec --support-email")

    # L'API exige que son URL canonique figure dans la liste des origines.
    # L'insérer en premier permet de déployer un seul domaine sans le répéter.
    # Dédupliquer après normalisation conserve l'ordre des alias explicitement saisis.
    public_web_url = _https_origin(public_web_url, "--public-web-url")
    origins = [public_web_url]
    origins.extend(_https_origin(url, "--allowed-web-origin") for url in allowed_web_origins)
    origins = list(dict.fromkeys(origins))

    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    now = datetime.now(UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Crin Serein Railway demo CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=730))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    server = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, database_host)]))
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(database_host)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_pem = ca.public_bytes(serialization.Encoding.PEM)
    server_pem = server.public_bytes(serialization.Encoding.PEM)
    server_key_pem = server_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    write_private_file(
        directory / "postgres_ca.key",
        ca_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    write_private_file(directory / "postgres_ca.crt", ca_pem)
    write_private_file(directory / "postgres_server.crt", server_pem)
    write_private_file(directory / "postgres_server.key", server_key_pem)
    database = {
        "RAILWAY_DOCKERFILE_PATH": "deploy/railway/postgres.Dockerfile",
        "POSTGRES_DB": "crin_serein_demo",
        "POSTGRES_USER": "crin_demo_admin",
        "POSTGRES_PASSWORD": secrets.token_urlsafe(36),
        "POSTGRES_MIGRATION_USER": "crin_demo_migrations",
        "POSTGRES_MIGRATION_PASSWORD": secrets.token_urlsafe(36),
        "POSTGRES_APP_USER": "crin_demo_app",
        "POSTGRES_APP_PASSWORD": secrets.token_urlsafe(36),
        "POSTGRES_CA_CERT_B64": base64.b64encode(ca_pem).decode("ascii"),
        "POSTGRES_SERVER_CERT_B64": base64.b64encode(server_pem).decode("ascii"),
        "POSTGRES_SERVER_KEY_B64": base64.b64encode(server_key_pem).decode("ascii"),
        "PGDATA": "/var/lib/postgresql/18/docker",
    }
    api = {
        "PORT": "8000",
        "ENVIRONMENT": "production",
        "PUBLIC_WEB_URL": public_web_url,
        # Settings attend un tableau JSON dans cette variable, même avec un seul domaine.
        "ALLOWED_WEB_ORIGINS": json.dumps(origins, separators=(",", ":")),
        "AUTH_COOKIE_SECURE": "true",
        "DEMO_MODE": "true",
        "DEMO_MAX_HORSES": "15",
        "DEMO_MAX_CARE_EVENTS": "200",
        "DEMO_MAX_REMINDERS": "100",
        "DEMO_MAX_PHOTO_BYTES": str(20 * 1024 * 1024),
        "DEMO_WRITE_LIMIT": "30",
        "DEMO_WRITE_WINDOW_SECONDS": "60",
        "EMAIL_MODE": "disabled",
        "ACCOUNT_JOBS_ENABLED": "false",
        "ACCOUNT_SUPPORT_EMAIL": support_email,
        "POSTGRES_HOST": "${{Postgres.RAILWAY_PRIVATE_DOMAIN}}",
        "POSTGRES_PORT": "5432",
        "POSTGRES_DB": "${{Postgres.POSTGRES_DB}}",
        "POSTGRES_USER": "${{Postgres.POSTGRES_APP_USER}}",
        "POSTGRES_PASSWORD": "${{Postgres.POSTGRES_APP_PASSWORD}}",
        "POSTGRES_MIGRATION_USER": "${{Postgres.POSTGRES_MIGRATION_USER}}",
        "POSTGRES_MIGRATION_PASSWORD": "${{Postgres.POSTGRES_MIGRATION_PASSWORD}}",
        "POSTGRES_CA_CERT_B64": "${{Postgres.POSTGRES_CA_CERT_B64}}",
        "POSTGRES_SSLMODE": "verify-full",
        "TRUSTED_PROXY_SECRET": secrets.token_urlsafe(36),
    }
    web = {
        "PORT": "8080",
        # Caddy relaie les appels sur chaque domaine de Web. L'URL relative
        # garde les requêtes et les cookies sur l'origine visitée, alias compris.
        "VITE_API_BASE_URL": "/api",
        "VITE_DEMO_MODE": "true",
        "API_UPSTREAM": "http://${{Api.RAILWAY_PRIVATE_DOMAIN}}:8000",
        "API_PROXY_SECRET": "${{Api.TRUSTED_PROXY_SECRET}}",
    }
    for name, values in (("postgres", database), ("api", api), ("web", web)):
        content = "# Variables privées à importer dans Railway ; ne pas versionner.\n"
        content += "".join(f"{key}={value}\n" for key, value in values.items())
        write_private_file(directory / f"{name}.env", content.encode("utf-8"))


def main(argv: Sequence[str] | None = None) -> None:
    """Préparer une instance à partir de ses domaines, sans contacter Railway."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database-host", required=True, help="Nom privé exact de Postgres dans Railway."
    )
    parser.add_argument("--support-email", required=True, help="Adresse de support de la démo.")
    parser.add_argument(
        "--public-web-url",
        required=True,
        metavar="URL",
        help="Origine HTTPS principale de Web (ex. https://demo.example.org), sans chemin.",
    )
    parser.add_argument(
        "--allowed-web-origin",
        action="append",
        default=[],
        metavar="URL",
        help="Origine HTTPS supplémentaire de Web. Répéter cette option pour chaque alias.",
    )
    parser.add_argument(
        "--directory",
        type=Path,
        default=Path(".secrets/railway-demo"),
        help="Dossier privé à créer (par défaut %(default)s).",
    )
    arguments = parser.parse_args(argv)
    try:
        prepare(
            arguments.directory,
            arguments.database_host,
            arguments.support_email,
            public_web_url=arguments.public_web_url,
            allowed_web_origins=arguments.allowed_web_origin,
        )
    except ValueError as error:
        parser.error(str(error))
    except FileExistsError:
        parser.error("Le dossier existe déjà. Choisissez un dossier neuf avec --directory.")
    print("Variables Railway créées dans le dossier privé. Aucun secret affiché.")
    print("Le certificat serveur expire dans un an. Prévoyez son renouvellement avant expiration.")


if __name__ == "__main__":
    main()
