"""Vérifier les exclusions du backend avec Git et Docker sur des chemins fictifs.

Git doit conserver les modèles et les ressources du dépôt. Docker ne doit recevoir
que les fichiers nécessaires aux images. Les deux contrôles lisent uniquement les
règles du projet et ne copient aucune donnée locale dans les répertoires d'essai.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Tester aussi les dossiers autorisés par Docker. Une exception récursive pour
# le code Python peut réintroduire un fichier privé si seule sa racine est exclue.
PRIVATE = {
    ".env",
    ".env.production",
    "deploy/.env.example",
    ".secrets/postgres_app_password",
    "api.env",
    "deploy/railway/web.env.old",
    "src/mail/smtp_password",
    "scripts/.pgpass",
    "pgpass.conf",
    "config/.docker/config.json",
    "src/config/credentials.json",
    "scripts/settings.local.yml",
    "tests/fixtures/config.private.toml",
    "keys/id_ed25519",
    "server.key",
    "src/crin_serein/auth/assets/server.pem",
    "scripts/client.pfx",
    "tests/fixtures/ca.crt",
    "alembic/versions/latest.sql",
    "backup.sql.gz",
    "scripts/archive.sql.bz2",
    "tests/data/production.dump.zst",
    "database.backup",
    "dev.db-wal",
    "data.sqlite3-shm",
    "backups/2026-01-01",
    "src/.secrets/settings.py",
    "scripts/.venv/lib/package.py",
    "tests/backups/old.py",
    "alembic/versions/archive.sql.py",
}
# Ces fichiers doivent pouvoir être relus dans Git. Les règles GitHub et la
# configuration de l'hôte ne servent à construire aucune des images. Vérifier
# aussi leur absence dans le contexte, avant même les COPY des Dockerfiles.
HOST_ONLY = {
    ".env.example",
    ".github/dependabot.yml",
    ".github/rulesets/branches.json",
    ".github/workflows/ci.yml",
    # GitHub lit le formulaire privé et sa politique dans la branche par défaut.
    # Ces instructions pour les contributeurs restent hors des images de l'API.
    ".github/VULNERABILITY_REPORT.yml",
    "SECURITY.md",
    # Les formulaires publics et les consignes accompagnent le clone Git.
    # Le constructeur de l’image n’en a pas besoin pour installer ou tester l’API.
    ".github/ISSUE_TEMPLATE/bug_report.yml",
    ".github/pull_request_template.md",
    "CONTRIBUTING.md",
    "AGENTS.md",
    "compose.db-local.yaml",
    "compose.mail-local.yaml",
    "compose.yaml",
}
BUILD = {
    "pyproject.toml",
    "poetry.lock",
    "src/crin_serein/main.py",
    "src/crin_serein/auth/assets/email.html",
    "src/crin_serein/auth/assets/logo.png",
    "src/crin_serein/auth/assets/logo.svg",
    "alembic.ini",
    "alembic/env.py",
    "alembic/script.py.mako",
    "alembic/versions/migration.py",
    "scripts/initialize_local.py",
    "tests/test_file_exclusions.py",
    "docker/postgres/entrypoint.sh",
    "docker/postgres/pg_hba.conf",
    "deploy/railway/init-roles.sh",
    "deploy/railway/postgres-entrypoint.sh",
}


@pytest.mark.skipif(shutil.which("git") is None, reason="La vérification nécessite Git")
def test_git_excludes_private_files_only(tmp_path: Path) -> None:
    """Contrôler les motifs du projet sans hériter des exclusions du poste de travail."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    git = ["git", "-c", f"core.excludesFile={os.devnull}", "-c", "core.ignoreCase=false"]
    subprocess.run(
        [*git, "init", "--quiet", "--template="], cwd=tmp_path, env=environment, check=True
    )
    shutil.copyfile(ROOT / ".gitignore", tmp_path / ".gitignore")

    # Git sait interroger des chemins inexistants. Inutile de créer les clés ou
    # les sauvegardes. Seul le modèle à la racine doit échapper à la règle *.env.*.
    # Le séparateur nul évite de modifier les noms avec les fins de ligne Windows.
    paths = sorted(PRIVATE | HOST_ONLY | BUILD)
    result = subprocess.run(
        [*git, "check-ignore", "--no-index", "--stdin", "-z"],
        input=("\0".join(paths) + "\0").encode(),
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=True,
    )
    assert set(result.stdout.decode().rstrip("\0").split("\0")) == PRIVATE


@pytest.mark.skipif(
    os.environ.get("CRIN_TEST_DOCKERIGNORE") != "1",
    reason="Activer CRIN_TEST_DOCKERIGNORE=1 sur un poste avec Docker",
)
def test_docker_context_contains_only_build_inputs(tmp_path: Path) -> None:
    """Faire appliquer les motifs par Docker sans télécharger d'image ni lancer de service."""
    context = tmp_path / "context"
    context.mkdir()
    shutil.copyfile(ROOT / ".dockerignore", context / ".dockerignore")
    for name in PRIVATE | HOST_ONLY | BUILD:
        path = context / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")

    # COPY prend ici tout le contexte. Un COPY plus ciblé masquerait une fuite
    # dans les exclusions. La sortie locale reste hors du répertoire transmis.
    (context / "Dockerfile").write_bytes(b"FROM scratch\nCOPY . /\n")
    output = tmp_path / "output"
    subprocess.run(
        ["docker", "build", "--network=none", "--output", f"type=local,dest={output}", "."],
        cwd=context,
        check=True,
    )
    files = {path.relative_to(output).as_posix() for path in output.rglob("*") if path.is_file()}
    assert files == BUILD
