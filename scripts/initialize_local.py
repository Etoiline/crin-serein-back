"""Générer les secrets et les certificats de développement sans les afficher ni les écraser.

L'initialisation prépare .env et les fichiers de .secrets avec des valeurs propres à la
machine. Une relance doit préserver les identifiants déjà utilisés par un volume
existant. Sous Compose, seuls les fichiers lus par les services Python reçoivent
un droit de lecture pour leur groupe. L'outil ne lance aucune migration.
"""

import argparse
import ipaddress
import os
import secrets
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from dotenv import dotenv_values

# Compose monte chaque fichier séparément dans /run/secrets. Le rôle de préparation
# SQL lit les trois mots de passe. L'API et les migrations ne reçoivent que le leur
# et le certificat public de confiance. La clé de l'autorité reste sur l'hôte.
PYTHON_SECRETS = (
    "postgres_admin_password",
    "postgres_migration_password",
    "postgres_app_password",
    "postgres_ca.crt",
)
PRIVATE_TLS_FILES = ("postgres_ca.key", "postgres_server.key", "postgres_server.crt")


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


def configure_compose_permissions(directory: Path) -> None:
    """Partager les seuls fichiers nécessaires, sans ouvrir le dossier aux autres comptes.

    Le lanceur a déjà adopté l'UID du propriétaire du clone et conservé le groupe
    des services. Docker monte les fichiers directement, le groupe n'a donc pas
    besoin de traverser .secrets sur l'hôte. Le serveur PostgreSQL copie sa clé
    et son certificat au démarrage avant de changer d'utilisateur.
    """
    if sys.platform == "win32":
        raise RuntimeError("Le mode --compose s'exécute dans le conteneur Linux init-local")
    directory.chmod(0o700)
    for name in (*PYTHON_SECRETS, *PRIVATE_TLS_FILES):
        # Travailler sur le même descripteur du contrôle jusqu'au changement de
        # droits. Un lien ne doit jamais étendre la portée de l'opération à un
        # autre fichier. Ne pas parcourir les secrets SMTP ou Railway voisins.
        descriptor = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"Fichier de secret local non valide : {name}")
            shared = name in PYTHON_SECRETS
            if shared and info.st_gid != os.getgid():
                # Une première génération sur l'hôte ou un dossier avec le bit
                # setgid peut avoir transmis un autre groupe. Le propriétaire
                # peut choisir son propre groupe sans privilège de changement d'UID.
                os.fchown(descriptor, -1, os.getgid())
            os.fchmod(descriptor, 0o640 if shared else 0o600)
        finally:
            os.close(descriptor)


def initialize(directory: Path, *, compose: bool = False) -> None:
    """Préserver les identifiants existants et préparer les fichiers de démarrage."""
    directory = directory.resolve()
    env_file = directory / ".env"
    secret_directory = directory / ".secrets"
    if env_file.is_symlink() or secret_directory.is_symlink():
        raise ValueError("La configuration locale et le dossier de secrets doivent être sans lien")
    environment = dotenv_values(env_file)
    template = (directory / ".env.example").read_text(encoding="utf-8")
    secret_directory.mkdir(mode=0o700, exist_ok=True)
    # Contrôler les chemins existants avant de lire un mot de passe ou de créer
    # un certificat manquant. Les secrets fournis par d'autres services sont ignorés.
    for filename in (*PYTHON_SECRETS, *PRIVATE_TLS_FILES):
        candidate = secret_directory / filename
        if candidate.is_symlink() or (candidate.exists() and not candidate.is_file()):
            raise ValueError(f"Fichier de secret local non valide : {filename}")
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
    if compose:
        configure_compose_permissions(secret_directory)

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
    # Un fichier temporaire privé dans le même dossier permet de remplacer .env
    # en une fois. En cas d'échec, la configuration précédente reste utilisable.
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, prefix=".env.", delete_on_close=False
    ) as output:
        output.write("\n".join(lines) + "\n")
        output.close()
        Path(output.name).replace(env_file)


def main() -> None:
    """Lancer la préparation explicite de l'environnement de développement."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path.cwd())
    parser.add_argument(
        "--compose",
        action="store_true",
        help="Autoriser le groupe du conteneur à lire les fichiers PostgreSQL qui lui sont montés.",
    )
    arguments = parser.parse_args()
    initialize(arguments.directory, compose=arguments.compose)
    print("Configuration locale et secrets prêts ; aucun mot de passe affiché.")


if __name__ == "__main__":
    main()
