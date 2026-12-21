"""Vérifier la préparation publique avec des dépôts Git locaux et des identités fictives.

Les essais inspectent les objets du dépôt produit, y compris ceux qu'un simple
git log ne montrerait pas. Aucun test ne lit l'identité Git réelle de la machine.
"""

import shutil
from pathlib import Path

import pytest

from scripts.prepare_public import git, prepare_public

# L'image de développement Docker ne contient pas Git. Le poste de travail
# et le job de tests Python exécutent ces scénarios sur de vrais objets Git.
pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="Git est requis pour la copie")

PRIVATE = "personne@example.test"
PUBLIC = "42+CompteTest@users.noreply.github.com"


@pytest.fixture
def private_repo(tmp_path: Path) -> Path:
    """Conserver un tag privé et un ancien fichier sensible, corrigé au second commit."""
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "--quiet", "--initial-branch=dev", "--template=")
    git(source, "config", "user.name", "Identité privée")
    git(source, "config", "user.email", PRIVATE)
    notice = source / "notice.txt"
    notice.write_text(f"Contact privé {PRIVATE}", encoding="utf-8")
    git(source, "add", "notice.txt")
    git(source, "commit", "-m", "Ancienne adresse de test")
    git(source, "tag", "-a", "ancien", "-m", "Tag privé")

    notice.write_text("Version validée", encoding="utf-8")
    (source / ".env.example").write_text("DEMO_MODE=false\n", encoding="utf-8")
    git(source, "add", "notice.txt", ".env.example")
    git(source, "commit", "-m", "Corriger le fichier")
    git(source, "config", "user.email", PUBLIC)
    return source


def test_public_snapshot_is_independent(
    private_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copier le contenu validé sans importer les auteurs, les tags ou les anciens objets."""
    public = tmp_path / "copie publique"
    head = git(private_repo, "rev-parse", "HEAD")
    tree = git(private_repo, "rev-parse", "HEAD^{tree}")
    # Un brouillon indexé et un fichier de configuration local ne font pas
    # partie du dernier commit, même si Git les voit dans le répertoire privé.
    (private_repo / "notice.txt").write_text(PRIVATE, encoding="utf-8")
    git(private_repo, "add", "notice.txt")
    (private_repo / ".env").write_text("BROUILLON=1", encoding="utf-8")
    before = git(private_repo, "status", "--porcelain")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", PRIVATE)
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", PRIVATE)
    # Exercer la commande documentée depuis la racine du dépôt privé.
    monkeypatch.chdir(private_repo)
    commit = prepare_public(private_repo, Path("..") / public.name)

    assert git(public, "rev-list", "--all").decode().splitlines() == [commit]
    assert git(public, "for-each-ref", "--format=%(refname)") == b"refs/heads/main\n"
    assert git(public, "log", "-1", "--format=%an%n%ae%n%cn%n%ce").decode().splitlines() == [
        "CompteTest",
        PUBLIC,
        "CompteTest",
        PUBLIC,
    ]
    assert git(public, "config", "--local", "user.email").decode().strip() == PUBLIC
    assert not git(public, "remote")
    assert git(public, "rev-parse", "HEAD^{tree}") == tree
    assert not git(public, "status", "--porcelain")
    assert (public / ".env.example").is_file() and not (public / ".env").exists()

    # Une copie de .git suivie d'un changement de branche laisserait des objets
    # récupérables. Vérifier aussi l'absence de stockage partagé avec la source.
    objects = git(public, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
    reachable = git(public, "rev-list", "--objects", "--no-object-names", "HEAD")
    assert set(objects.splitlines()) == set(reachable.splitlines())
    assert not (public / ".git/objects/info/alternates").exists()
    assert git(private_repo, "rev-parse", "HEAD") == head
    assert git(private_repo, "tag") == b"ancien\n"
    assert git(private_repo, "status", "--porcelain") == before


@pytest.mark.parametrize("filename", ["notice.txt", ".env", "api.env", ".secrets/key"])
def test_refuse_private_content(private_repo: Path, tmp_path: Path, filename: str) -> None:
    """Refuser aussi une adresse en majuscules dans un fichier pourtant ordinaire."""
    path = private_repo / filename
    path.parent.mkdir(exist_ok=True)
    path.write_text(PRIVATE.upper() if filename == "notice.txt" else "exemple", encoding="utf-8")
    git(private_repo, "add", filename)
    git(private_repo, "commit", "-m", "Simuler une erreur")
    destination = tmp_path / "public"
    with pytest.raises(ValueError) as error:
        prepare_public(private_repo, destination)
    assert PRIVATE not in str(error.value).lower()
    assert not destination.exists()


def test_refuse_forced_backup_from_committed_rules(private_repo: Path, tmp_path: Path) -> None:
    """Un brouillon du .gitignore ne doit pas masquer une sauvegarde déjà enregistrée."""
    rules = private_repo / ".gitignore"
    rules.write_text("*.sql.*\n", encoding="utf-8")
    (private_repo / "latest.sql.gz").write_bytes(b"test")
    git(private_repo, "add", ".gitignore")
    git(private_repo, "add", "--force", "latest.sql.gz")
    git(private_repo, "commit", "-m", "Simuler une sauvegarde ajoutée de force")
    rules.write_text("", encoding="utf-8")

    destination = tmp_path / "public"
    with pytest.raises(ValueError, match="fichier suivi"):
        prepare_public(private_repo, destination)
    assert not destination.exists()


def test_keep_existing_repositories_and_refuse_personal_identity(
    private_repo: Path, tmp_path: Path
) -> None:
    """Ne pas écraser une publication précédente ni créer un dépôt imbriqué."""
    existing = tmp_path / "public"
    existing.mkdir()
    for destination in (existing, private_repo, private_repo / "public"):
        with pytest.raises(ValueError, match="nouveau dossier"):
            prepare_public(private_repo, destination)
    assert not list(existing.iterdir())
    git(private_repo, "config", "user.email", PRIVATE)
    with pytest.raises(ValueError, match="noreply"):
        prepare_public(private_repo, tmp_path / "autre")
