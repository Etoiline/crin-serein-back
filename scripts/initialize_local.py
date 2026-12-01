"""Générer les secrets et les certificats de développement sans les afficher ni les écraser.

L'initialisation prépare .env et les fichiers de .secrets avec des valeurs propres à la
machine. Une relance doit préserver les identifiants déjà utilisés par un volume
existant ; générer les fichiers n'applique pas les migrations de la base.
"""

import argparse
import ipaddress
import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from dotenv import dotenv_values


def write_private_file(path: Path, content: bytes) -> None:
    """Créer un fichier privé exclusivement ; les secrets existants restent inchangés."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as destination:
        destination.write(content)


def create_local_certificates(directory: Path) -> None:
    """Signer le serveur local pour db, localhost et 127.0.0.1 avec une autorité privée locale."""
    paths = [
        directory / name
        for name in (
            "postgres_ca.key",
            "postgres_ca.crt",
            "postgres_server.key",
            "postgres_server.crt",
        )
    ]
    if all(path.is_file() for path in paths):
        certificate = x509.load_pem_x509_certificate(paths[3].read_bytes())
        if certificate.not_valid_after_utc <= datetime.now(UTC):
            raise ValueError("Le certificat local a expiré ; renouveler les certificats PostgreSQL")
        return
    if any(path.exists() for path in paths):
        raise ValueError("Certificats locaux incomplets ; aucune clé existante n'a été remplacée")

    now = datetime.now(UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Crin Serein local CA")])
    ca_certificate = (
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
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "db")]))
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("db"),
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    for path, key in ((paths[0], ca_key), (paths[2], server_key)):
        write_private_file(
            path,
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
    for path, certificate in ((paths[1], ca_certificate), (paths[3], server_certificate)):
        write_private_file(path, certificate.public_bytes(serialization.Encoding.PEM))


def initialize(directory: Path) -> None:
    """Reprendre le compte administrateur existant et produire un .env sans mots de passe."""
    directory = directory.resolve()
    environment = dotenv_values(directory / ".env")
    template = (directory / ".env.example").read_text(encoding="utf-8")
    secret_directory = directory / ".secrets"
    secret_directory.mkdir(mode=0o700, exist_ok=True)
    admin_user = environment.get("POSTGRES_ADMIN_USER")
    if not admin_user:
        # L'ancien POSTGRES_USER était administrateur : conserver sa connexion et les données.
        admin_user = environment.get("POSTGRES_USER") or "crin_serein_admin"
    legacy_password = environment.get("POSTGRES_PASSWORD")
    for name in ("admin", "migration", "app"):
        path = secret_directory / f"postgres_{name}_password"
        if path.exists():
            if not path.read_text(encoding="utf-8").rstrip("\r\n"):
                raise ValueError("Un fichier de secret PostgreSQL existant est vide")
            continue
        password = (
            legacy_password if name == "admin" and legacy_password else secrets.token_urlsafe(32)
        )
        write_private_file(path, (password + "\n").encode("utf-8"))
    create_local_certificates(secret_directory)

    overrides = {
        key: value
        for key, value in environment.items()
        if value is not None and key not in {"POSTGRES_PASSWORD", "POSTGRES_USER"}
    }
    overrides["POSTGRES_ADMIN_USER"] = admin_user
    overrides["POSTGRES_USER"] = (
        (environment.get("POSTGRES_USER") or "crin_serein_app")
        if environment.get("POSTGRES_ADMIN_USER")
        else "crin_serein_app"
    )
    lines = []
    for line in template.splitlines():
        key, separator, value = line.partition("=")
        if separator and not key.startswith("#"):
            value = overrides.get(key) or value
            line = f"{key}={value}"
        lines.append(line)
    # Remplacer uniquement la configuration, une fois les secrets générés et vérifiés.
    (directory / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    """Lancer la préparation explicite de l'environnement de développement."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path.cwd())
    arguments = parser.parse_args()
    initialize(arguments.directory)
    print("Configuration locale et secrets prêts ; aucun mot de passe affiché.")


if __name__ == "__main__":
    main()
