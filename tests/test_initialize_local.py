"""Vérifier que la préparation locale conserve les secrets et protège l'ancienne configuration.

Chaque scénario travaille dans un dossier temporaire. Sous Linux, les contrôles
distinguent les fichiers montés dans les services Python des clés réservées à
l'hôte et au démarrage de PostgreSQL. Aucun secret du poste n'est consulté.
"""

import os
import stat
import sys
from pathlib import Path

import pytest
from cryptography import x509

from scripts.initialize_local import initialize
from scripts.verify_ci import check_local_files


def test_existing_database_credentials_are_preserved(tmp_path: Path) -> None:
    """Passer d'un compte unique aux comptes séparés sans changer l'administrateur existant."""
    template = Path(".env.example").read_text(encoding="utf-8")
    (tmp_path / ".env.example").write_text(template, encoding="utf-8")
    password = "existing-private-password"
    (tmp_path / ".env").write_text(
        f"POSTGRES_USER=legacy_admin\nPOSTGRES_PASSWORD={password}\nAPI_PORT=8123\n",
        encoding="utf-8",
    )

    initialize(tmp_path)
    before = {path.name: path.read_bytes() for path in (tmp_path / ".secrets").iterdir()}
    initialize(tmp_path)
    after = {path.name: path.read_bytes() for path in (tmp_path / ".secrets").iterdir()}
    environment = (tmp_path / ".env").read_text(encoding="utf-8")

    assert before == after
    assert before["postgres_admin_password"].decode().rstrip("\n") == password
    assert before["postgres_app_password"] != before["postgres_migration_password"]
    assert password not in environment
    assert "POSTGRES_PASSWORD=" not in environment
    assert "POSTGRES_ADMIN_USER=legacy_admin" in environment
    assert "POSTGRES_USER=crin_serein_app" in environment
    assert "API_PORT=8123" in environment
    certificate = x509.load_pem_x509_certificate(before["postgres_server.crt"])
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert {"db", "localhost"} <= set(names.get_values_for_type(x509.DNSName))


@pytest.mark.skipif(sys.platform != "linux", reason="Les modes du montage sont ceux de Linux")
def test_compose_permissions_keep_existing_secrets_private(tmp_path: Path) -> None:
    """Relancer Compose sur des secrets initialement créés avec les seuls droits de l'hôte."""
    (tmp_path / ".env.example").write_text("API_PORT=8001\n", encoding="utf-8")
    initialize(tmp_path)
    directory = tmp_path / ".secrets"
    original = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in directory.iterdir())

    # Un service SMTP et le déploiement Railway peuvent partager le dossier.
    # Aucun parcours récursif ne doit donner leur contenu au groupe de l'API.
    smtp = directory / "smtp_password"
    smtp.write_bytes(b"test")
    smtp.chmod(0o600)
    railway = directory / "railway-demo"
    railway.mkdir(mode=0o700)
    initialize(tmp_path, compose=True)
    assert stat.S_IMODE(smtp.stat().st_mode) == 0o600
    assert stat.S_IMODE(railway.stat().st_mode) == 0o700
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
    for name, content in original.items():
        path = directory / name
        assert path.read_bytes() == content
        shared = name.endswith("_password") or name == "postgres_ca.crt"
        assert stat.S_IMODE(path.stat().st_mode) == (0o640 if shared else 0o600)
        if shared and sys.platform == "linux":
            assert path.stat().st_gid == os.getgid()


@pytest.mark.skipif(sys.platform != "linux", reason="Les modes du montage sont ceux de Linux")
def test_ci_detects_incorrect_permissions_before_startup(tmp_path: Path) -> None:
    """Un mode trop ouvert ou trop fermé doit échouer sans réparation implicite de la CI."""
    (tmp_path / ".env.example").write_text("API_PORT=8001\n", encoding="utf-8")
    initialize(tmp_path, compose=True)
    snapshot = check_local_files(tmp_path)
    for name, wrong_mode in [("postgres_ca.key", 0o640), ("postgres_app_password", 0o600)]:
        path = tmp_path / ".secrets" / name
        path.chmod(wrong_mode)
        with pytest.raises(ValueError, match=name):
            check_local_files(tmp_path)
        assert stat.S_IMODE(path.stat().st_mode) == wrong_mode
        initialize(tmp_path, compose=True)
        assert check_local_files(tmp_path) == snapshot


@pytest.mark.skipif(sys.platform != "linux", reason="Liens et droits du montage Linux")
@pytest.mark.parametrize("kind", ["directory", "symlink", "hardlink"])
def test_compose_rejects_linked_secrets(tmp_path: Path, kind: str) -> None:
    """Un nom réservé ne permet pas de partager un fichier qui se trouve ailleurs."""
    (tmp_path / ".env.example").write_text("API_PORT=8001\n", encoding="utf-8")
    outside = tmp_path / "private"
    outside.mkdir(mode=0o700)
    original = outside / "password"
    original.write_bytes(b"test")
    original.chmod(0o600)
    directory = tmp_path / ".secrets"
    if kind == "directory":
        directory.symlink_to(outside, target_is_directory=True)
    else:
        directory.mkdir(mode=0o700)
        link = directory / "postgres_admin_password"
        if kind == "symlink":
            link.symlink_to(original)
        else:
            link.hardlink_to(original)

    with pytest.raises(ValueError):
        initialize(tmp_path, compose=True)
    assert original.read_bytes() == b"test"
    assert stat.S_IMODE(original.stat().st_mode) == 0o600
    assert not (tmp_path / ".env").exists()
