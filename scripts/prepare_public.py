"""Préparer une copie Git indépendante du dernier état enregistré du backend.

Le dépôt privé conserve ses branches, ses tags et ses auteurs. La copie locale
commence par un seul commit sur main, sous le pseudonyme GitHub du responsable.
Elle n'a aucun dépôt distant et sa préparation ne fait aucun appel réseau.
"""

import argparse
import os
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

NOREPLY = re.compile(r"(?:[0-9]+\+)?([a-zA-Z0-9-]+)@users\.noreply\.github\.com")


def git(directory: Path, *args: str, data: bytes = b"") -> bytes:
    """Exécuter Git dans le dépôt indiqué sans hériter de l'identité de la machine.

    Un terminal ouvert par Git peut imposer le dépôt, l'index ou l'auteur par
    des variables d'environnement. La copie doit utiliser son propre index et
    sa seule identité locale, même si le compte global porte une adresse privée.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    # Sous Windows, le chemin du répertoire temporaire et les sous-dossiers
    # du projet peuvent dépasser 260 caractères. Ce réglage reste limité
    # à la commande en cours et ne modifie aucune préférence de la machine.
    return subprocess.run(
        ["git", "-c", "core.longpaths=true", *args],
        cwd=directory,
        env=env,
        input=data,
        capture_output=True,
        check=True,
    ).stdout


def check_snapshot(source: Path, tree: str) -> None:
    """Refuser un fichier privé ou une ancienne adresse recopiée dans les sources.

    Repartir d'un arbre Git retire les métadonnées des anciens commits. Une adresse
    collée dans un commentaire resterait cependant dans le fichier publié. Les
    adresses à chercher transitent en mémoire, sans apparaître dans les arguments
    des commandes, les messages d'erreur ou un fichier de configuration.
    """
    authors = git(source, "log", "--all", "--format=%ae%n%ce").splitlines()
    taggers = git(source, "for-each-ref", "--format=%(taggeremail:trim)", "refs/tags").splitlines()
    private = {
        email.lower()
        for email in authors + taggers
        if email and not email.lower().endswith(b"@users.noreply.github.com")
    }
    for entry in git(source, "ls-tree", "-r", "-z", tree).split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        path = PurePosixPath(name.decode("utf-8").lower())
        # Un lien ou un sous-module pourrait pointer vers une ressource extérieure.
        # Seuls les fichiers ordinaires du projet sont attendus dans la copie.
        if metadata.split()[0] not in (b"100644", b"100755"):
            raise ValueError("La copie publique contient un lien ou un sous-module.")
        if (
            ".secrets" in path.parts
            or path.name.endswith((".env", ".key", ".pem", ".p12", ".pfx"))
            or (path.name.startswith(".env.") and path.name != ".env.example")
            or any(email in name.lower() for email in private)
        ):
            raise ValueError("Un nom de fichier sensible empêche la préparation publique.")
    if private:
        # Chercher les adresses littérales sans tenir compte de la casse, y
        # compris dans les fichiers binaires. Le mode silencieux masque les lignes.
        try:
            git(source, "grep", "-qaiF", "-f", "-", tree, "--", data=b"\n".join(private))
        except subprocess.CalledProcessError as error:
            # Seul le code 1 signifie que la recherche s'est terminée sans résultat.
            if error.returncode != 1:
                raise
        else:
            raise ValueError("Une adresse privée de l'historique figure dans les fichiers.")


def prepare_public(source: Path, destination: Path) -> str:
    """Créer un historique neuf sans écrire dans le dépôt source ni remplacer une copie."""
    source = source.resolve()
    # Partir du répertoire d'appel pour interpréter « .. », y compris quand
    # la destination voisine n'existe pas encore sous Windows. Résoudre ensuite
    # les liens des répertoires parents avant d'exclure le dépôt d'origine.
    requested = Path(os.path.abspath(destination))
    destination = requested.resolve()
    if os.path.lexists(requested) or destination.is_relative_to(source):
        raise ValueError("Choisissez un nouveau dossier en dehors du dépôt privé.")

    email = git(source, "config", "--local", "--get", "user.email").decode().strip()
    identity = NOREPLY.fullmatch(email)
    if not identity:
        raise ValueError("Configurez l'adresse GitHub noreply dans le dépôt source.")
    name = identity.group(1)
    # Figer une seule révision. Les brouillons, les fichiers ignorés et même les
    # changements déjà indexés pour le prochain commit privé restent hors copie.
    tree = git(source, "rev-parse", "--verify", "HEAD^{tree}").decode().strip()
    check_snapshot(source, tree)

    # Construire et vérifier le nouvel historique avant de créer le dossier
    # demandé. Les objets privés ne transitent jamais par ce dépôt temporaire.
    with TemporaryDirectory(dir=destination.parent, prefix=".pub-") as work:
        public = Path(work) / "main"
        public.mkdir()
        git(public, "init", "--quiet", "--initial-branch=main", "--template=")
        git(public, "config", "--local", "user.name", name)
        git(public, "config", "--local", "user.email", email)

        # Donner à Git uniquement l'identifiant de l'arbre. Il peut suivre les
        # sous-dossiers et les fichiers, sans remonter vers les commits, les
        # anciennes branches ou les tags portant une adresse personnelle.
        # Les modes de fichiers et les octets sont conservés, même sous Windows.
        pack = git(source, "pack-objects", "--stdout", "--revs", data=f"{tree}\n".encode())
        # Déballer directement les objets évite les longs noms de fichiers
        # temporaires d'un index de paquet dans les dossiers Windows profonds.
        git(public, "unpack-objects", "-q", data=pack)
        git(public, "read-tree", tree)
        git(public, "checkout-index", "--all")

        # Un ajout forcé peut avoir enregistré une sauvegarde malgré le .gitignore.
        # Relire les règles du commit dans le dépôt temporaire écarte les changements
        # locaux et les exclusions personnelles. Refuser toute la copie évite de
        # laisser un fichier privé récupérable parmi les objets Git déjà déballés.
        if git(public, "ls-files", "--cached", "--ignored", "--exclude-per-directory=.gitignore"):
            raise ValueError("Un fichier suivi malgré le .gitignore bloque la copie publique.")
        git(public, "commit", "--quiet", "-m", "🎉 Create the initial Crin Serein backend snapshot")

        # Vérifier le contenu, l'absence de parent et les deux rôles de Git avant
        # de remettre le dossier. Aucune référence distante ne doit être configurée.
        info = git(public, "log", "--all", "--format=%T%n%P%n%ae%n%ce").decode().splitlines()
        if info != [tree, "", email, email] or git(public, "remote"):
            raise ValueError("L'historique public ne correspond pas à la copie attendue.")
        commit = git(public, "rev-parse", "HEAD").decode().strip()
        # Windows peut verrouiller le renommage d'un dépôt dont les fichiers
        # viennent d'être créés. Copier uniquement le dépôt neuf contrôlé ici.
        # copytree refuse aussi une destination créée pendant la préparation.
        shutil.copytree(public, destination)
    return commit


def main() -> None:
    """Demander une destination explicite et ne jamais afficher les anciennes identités."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="Nouveau dossier hors du dépôt privé")
    args = parser.parse_args()
    try:
        commit = prepare_public(Path(__file__).resolve().parents[1], args.destination)
    except ValueError as error:
        parser.error(str(error))
    except subprocess.CalledProcessError as error:
        # Ne pas reproduire les arguments ou la sortie brute de Git. Ils
        # peuvent contenir des chemins privés ou une identité mal configurée.
        parser.error(f"Échec de la commande Git {error.cmd[3]} (code {error.returncode}).")
    except OSError as error:
        parser.error(f"Vérifiez les droits et le dossier de destination (erreur {error.errno}).")
    print(f"Copie locale prête sur main, commit {commit}. Aucun envoi distant.")


if __name__ == "__main__":
    main()
