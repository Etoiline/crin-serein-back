"""Générer les variables et certificats d'une nouvelle démo Railway sans afficher les secrets.

Les trois fichiers .env sont à importer dans les services Postgres, Api et Web.
Le dossier de sortie doit être privé, ignoré par Git et encore inexistant. Aucune
connexion réseau n'est ouverte et aucun secret du développement n'est réutilisé.

La séparation des sorties Postgres, Api et Web documente les frontières entre services.
La CA et les certificats correspondent à l'hôte privé choisi ; le secret de relais HTTP
est distinct des mots de passe SQL et des identifiants publics de démo.
"""

import argparse
import base64
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from email_validator import validate_email

from scripts.initialize_local import write_private_file


def prepare(directory: Path, database_host: str, support_email: str) -> None:
    """Signer le nom privé réel, puis créer des fichiers séparés pour chaque service."""
    if not re.fullmatch(r"[a-z0-9-]+\.railway\.internal", database_host):
        raise ValueError("Recopiez le domaine privé exact du service PostgreSQL Railway")
    support_email = validate_email(support_email, check_deliverability=False).normalized
    if support_email.endswith((".test", ".invalid", "@example.com", "@example.org")):
        raise ValueError("Renseignez votre véritable adresse de support")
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
        "PUBLIC_WEB_URL": "https://crinserein.etoiline.dev",
        "ALLOWED_WEB_ORIGINS": '["https://crinserein.etoiline.dev"]',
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
        "VITE_API_BASE_URL": "/api",
        "VITE_DEMO_MODE": "true",
        "API_UPSTREAM": "http://${{Api.RAILWAY_PRIVATE_DOMAIN}}:8000",
        "API_PROXY_SECRET": "${{Api.TRUSTED_PROXY_SECRET}}",
    }
    for name, values in (("postgres", database), ("api", api), ("web", web)):
        content = "# Variables privées à importer dans Railway ; ne pas versionner.\n"
        content += "".join(f"{key}={value}\n" for key, value in values.items())
        write_private_file(directory / f"{name}.env", content.encode("utf-8"))


def main() -> None:
    """Demander les seules coordonnées réelles nécessaires à la préparation locale."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-host", required=True)
    parser.add_argument("--support-email", required=True)
    parser.add_argument("--directory", type=Path, default=Path(".secrets/railway-demo"))
    arguments = parser.parse_args()
    prepare(arguments.directory, arguments.database_host, arguments.support_email)
    print("Variables Railway créées dans le dossier privé ; aucun secret affiché.")
    print("Le certificat serveur expire dans un an ; prévoir son renouvellement avant expiration.")


if __name__ == "__main__":
    main()
