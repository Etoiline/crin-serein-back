"""Vérifier que la préparation locale conserve les secrets et protège l'ancienne configuration.

La préparation est exécutée dans le répertoire temporaire du scénario. Une relance
conserve le mot de passe déjà lié au volume et produit des certificats cohérents sans
devoir consulter les fichiers privés du développeur.
"""

from pathlib import Path

from cryptography import x509

from scripts.initialize_local import initialize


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
