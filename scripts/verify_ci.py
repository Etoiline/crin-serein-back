"""Exécuter les contrôles Docker, Alembic et PostgreSQL dans une pile jetable isolée.

Le script sert au workflow et à sa reproduction locale. Il copie les sources à
relire, génère ses propres secrets, attribue un nom UUID aux ressources Docker
et valide leur isolation avant tout démarrage ou nettoyage. Les migrations en
aller-retour et les tests SQL, y compris sur une base peuplée, ne touchent ainsi
pas le volume de développement.

La copie de sources exclut les secrets même s'ils étaient accidentellement suivis par
Git. L'isolation du nom de projet, des volumes et des ports est vérifiée avant les
commandes Docker ; le nettoyage reste attaché à cette pile temporaire.
"""

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import FrameType
from typing import Any


def copy_sources(source: Path, destination: Path) -> None:
    """Copier les fichiers Git suivis et les ajouts non ignorés avec leur contenu actuel.

    La copie inclut les changements non commités pour une relecture locale fidèle.
    Le séparateur nul préserve les noms de fichiers avec espaces. Les exclusions
    de secrets s'appliquent même à un fichier suivi par erreur ; les liens
    symboliques sont refusés pour éviter une lecture hors du dépôt copié.
    """
    files = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=source
    )
    for name in files.decode("utf-8").split("\0"):
        if not name:
            continue
        relative = Path(name)
        # Exclure les secrets même s'ils avaient été ajoutés à Git par erreur.
        if ".secrets" in relative.parts or (
            relative.name != ".env.example"
            and (relative.name == ".env" or relative.name.startswith(".env."))
        ):
            continue
        original = source / relative
        if original.is_symlink():
            raise ValueError("Un lien symbolique ne peut pas entrer dans la copie CI")
        if original.is_file():
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)


def check_isolation(model: dict[str, Any], workspace: Path, project: str) -> None:
    """Vérifier le modèle Compose résolu avant de permettre construction et nettoyage.

    Aucun port ne doit être publié, les images et ressources doivent porter le
    nom unique du projet, et tous les montages et secrets doivent rester dans la
    copie temporaire. Le réseau PostgreSQL doit être interne. Un refus conserve
    valid=False dans main : aucun nettoyage Compose ne sera alors exécuté.
    """
    for name, service in model["services"].items():
        if service.get("ports") or not service["image"].startswith(f"{project}-"):
            raise ValueError(f"Le service {name} publie un port ou partage une image locale")
        for volume in service.get("volumes", []):
            if volume["type"] == "bind" and not Path(volume["source"]).resolve().is_relative_to(
                workspace
            ):
                raise ValueError("Un montage accède à des fichiers hors de la copie CI")
    for collection in ("volumes", "networks"):
        for name, resource in model[collection].items():
            if resource.get("external") or resource["name"] != f"{project}_{name}":
                raise ValueError("Un réseau ou un volume n'appartient pas au projet CI")
    for secret in model["secrets"].values():
        if not Path(secret["file"]).resolve().is_relative_to(workspace):
            raise ValueError("Un secret provient d'un répertoire extérieur à la copie CI")
    if not model["networks"]["database"].get("internal"):
        raise ValueError("Le réseau PostgreSQL doit rester interne")


def check_local_files(workspace: Path) -> dict[str, bytes]:
    """Vérifier le résultat du démarrage rapide sans corriger les permissions à sa place.

    Ce contrôle reste indépendant du générateur et de ses dépendances Python.
    Les valeurs ne sortent pas du processus. Une seconde exécution doit retrouver
    les mêmes secrets, y compris les clés TLS qui identifient la base existante.
    """
    directory = workspace / ".secrets"
    expected = {
        "postgres_admin_password": 0o640,
        "postgres_migration_password": 0o640,
        "postgres_app_password": 0o640,
        "postgres_ca.crt": 0o640,
        "postgres_ca.key": 0o600,
        "postgres_server.crt": 0o600,
        "postgres_server.key": 0o600,
    }
    if directory.is_symlink() or {path.name for path in directory.iterdir()} != expected.keys():
        raise ValueError("Jeu de secrets inattendu dans la copie CI")

    files = {directory / name: mode for name, mode in expected.items()}
    files[workspace / ".env"] = 0o600
    for path, mode in [(directory, 0o700), *files.items()]:
        info = path.lstat()
        if path != directory and (not stat.S_ISREG(info.st_mode) or not info.st_size):
            raise ValueError(f"Fichier local absent, vide ou non ordinaire : {path.name}")
        # Docker Desktop traduit les permissions de l'hôte. Sur le runner Linux,
        # exiger les modes réels et l'UID du clone. Le démarrage des services
        # ci-dessous vérifie la lecture effective des fichiers montés par groupe.
        if sys.platform == "linux" and (
            info.st_uid != workspace.stat().st_uid or stat.S_IMODE(info.st_mode) != mode
        ):
            raise ValueError(f"Propriétaire ou mode incorrect pour {path.name}")
    return {name: (directory / name).read_bytes() for name in expected}


def interrupt(_number: int, _frame: FrameType | None) -> None:
    """Transformer SIGTERM en interruption traitée par le finally de la pile.

    Cela permet au runner d'annuler une exécution en demandant le même nettoyage
    limité que pour un échec de commande, plutôt qu'un arrêt brutal du script.
    """
    raise KeyboardInterrupt


def database_verification_steps(namespace: uuid.UUID) -> tuple[list[str], ...]:
    """Ordonner les retours de schéma et les vérifications dans la seule pile CI."""
    migrations = ["run", "--rm", "--no-deps", "migrations", "alembic"]
    populated = [
        "run",
        "--rm",
        "--no-deps",
        "--env",
        "CRIN_CI_POPULATED_MIGRATIONS=1",
        "database-tests",
        "python",
        "-m",
        "tests.populated_migrations",
        str(namespace),
    ]
    baseline = "0016_horse_sex_length"
    return (
        [*migrations, "current", "--check-heads"],
        [*migrations, "check"],
        # Arrêter l'API temporaire avant les retours de schéma pour isoler les données.
        ["stop", "api"],
        # Le retour complet reste réalisé sur une base neuve avant d'insérer les témoins.
        [*migrations, "downgrade", "0001_initialize_backend"],
        [*migrations, "upgrade", baseline],
        # Le rôle API peuple l'ancien schéma, puis le rôle migrations le fait évoluer.
        [*populated, "seed"],
        [*migrations, "upgrade", "head"],
        [*migrations, "check"],
        [*populated, "upgraded"],
        # Les révisions récentes et leur index peuvent être retirés sans perdre les témoins.
        [*migrations, "downgrade", baseline],
        [*populated, "baseline"],
        [*migrations, "upgrade", "head"],
        [*migrations, "current", "--check-heads"],
        [*migrations, "check"],
        [*populated, "final"],
        ["run", "--rm", "--no-deps", "database-tests"],
    )


def main() -> int:
    """Piloter le contrôle complet et retourner un code de succès ou d'échec.

    Une copie et un nom de projet neufs isolent chaque appel. Après validation,
    les images sont construites, les secrets générés et l'API attendue saine.
    Le schéma est vérifié à vide puis avec des données au fil des révisions
    récentes, avant les tests SQL ordinaires. Le finally retire les seules
    ressources du projet validé ;
    une erreur de nettoyage compte aussi comme échec de cette vérification.
    """
    source = Path(__file__).resolve().parents[1]
    namespace = uuid.uuid4()
    project = f"crin-serein-ci-{namespace.hex}"
    # Filtrer aussi les variables d'authentification et d'email empêche un fournisseur,
    # une origine HTTPS ou des durées de session de la machine de modifier les essais.
    # La copie utilise uniquement les valeurs publiques de son .env.example.
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            (
                "COMPOSE_",
                "POSTGRES_",
                "API_",
                "APP_",
                "AUTH_",
                "RATE_LIMIT_",
                "DATA_EXPORT_",
                "SMTP_",
                "EMAIL_",
                "MAIL_",
                "ACCOUNT_",
                "DEMO_",
            )
        )
        and key
        not in {
            "ENVIRONMENT",
            "PUBLIC_WEB_URL",
            "ALLOWED_WEB_ORIGINS",
            "VERIFICATION_TOKEN_SECONDS",
            "RESET_TOKEN_SECONDS",
        }
    }
    signal.signal(signal.SIGTERM, interrupt)
    with tempfile.TemporaryDirectory(prefix=f"{project}-") as temporary:
        workspace = Path(temporary).resolve()
        copy_sources(source, workspace)
        command = [
            "docker",
            "compose",
            "--project-name",
            project,
            "--project-directory",
            str(workspace),
            "--env-file",
            str(workspace / ".env.example"),
            "--file",
            str(workspace / "compose.yaml"),
            "--file",
            str(workspace / "compose.ci.yaml"),
            "--profile",
            "tools",
        ]
        valid = False
        failed = False
        print(f"Projet temporaire : {project}", flush=True)
        try:
            version = subprocess.check_output(
                ["docker", "compose", "version", "--short"], env=environment, text=True
            )
            match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
            if match is None or tuple(map(int, match.groups())) < (2, 24, 4):
                raise ValueError("Docker Compose 2.24.4 ou supérieur est nécessaire pour !reset")
            model = json.loads(
                subprocess.check_output(
                    [*command, "config", "--format", "json"], env=environment, text=True
                )
            )
            check_isolation(model, workspace, project)
            # Ce drapeau autorise uniquement le nettoyage de ressources dont les
            # noms et chemins viennent d'être contrôlés ; aucune pile locale n'est visée.
            valid = True
            # Les autres services partagent ces trois images aux noms propres à cet essai.
            subprocess.run(
                [*command, "build", "--pull", "db", "db-bootstrap", "api"],
                env=environment,
                check=True,
            )
            # Reproduire la commande du README sans imposer d'UID ni retoucher
            # les droits depuis l'hôte. Un tel ajustement masquerait un échec
            # pour un contributeur dont le clone appartient à un autre compte.
            initialize = [*command, "run", "--rm", "--no-deps", "init-local"]
            subprocess.run(initialize, env=environment, check=True)
            initial = check_local_files(workspace)
            subprocess.run(initialize, env=environment, check=True)
            if check_local_files(workspace) != initial:
                raise ValueError("La relance de l'initialisation a modifié les secrets PostgreSQL")
            subprocess.run(
                [*command, "up", "--detach", "--wait", "--wait-timeout", "120", "api"],
                env=environment,
                check=True,
            )
            for arguments in database_verification_steps(namespace):
                subprocess.run([*command, *arguments], env=environment, check=True)
        except (subprocess.CalledProcessError, OSError, ValueError, KeyboardInterrupt) as error:
            failed = True
            print(f"Échec des vérifications CI : {error}", file=sys.stderr)
            if valid:
                subprocess.run(
                    [*command, "logs", "--no-color", "--tail", "100"],
                    env=environment,
                    check=False,
                )
        finally:
            if valid:
                # Cette suppression est autorisée seulement après validation des noms et chemins.
                cleanup = subprocess.run(
                    [
                        *command,
                        "down",
                        "--volumes",
                        "--remove-orphans",
                        "--rmi",
                        "all",
                        "--timeout",
                        "10",
                    ],
                    env=environment,
                    check=False,
                )
                failed = failed or cleanup.returncode != 0
        return int(failed)


if __name__ == "__main__":
    sys.exit(main())
