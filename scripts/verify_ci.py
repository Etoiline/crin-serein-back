"""Exécuter les contrôles SQL ou le parcours Playwright dans une pile jetable isolée.

Le script sert au workflow et à sa reproduction locale. Il copie les sources à
relire, génère ses propres secrets, attribue un nom UUID aux ressources Docker
et valide leur isolation avant tout démarrage ou nettoyage. Les migrations en
aller-retour et les tests SQL, y compris sur une base peuplée, ne touchent ainsi
pas le volume de développement.

Avec --e2e, la même préparation démarre en plus la boîte SMTP et le vrai site
Caddy. Ce parcours utilise une base neuve distincte des retours de migrations
qui exigent l'absence de compte et de CGU publiées.

La copie de sources exclut les secrets même s'ils étaient accidentellement suivis par
Git. L'isolation du nom de projet, des volumes et des ports est vérifiée avant les
commandes Docker ; le nettoyage reste attaché à cette pile temporaire.
"""

import argparse
import json
import os
import re
import secrets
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


def check_isolation(
    model: dict[str, Any], workspace: Path, project: str, *, e2e: bool = False
) -> None:
    """Vérifier le modèle Compose résolu avant de permettre construction et nettoyage.

    Aucun port ne doit être publié, les images et ressources doivent porter le
    nom unique du projet, et tous les montages et secrets doivent rester dans la
    copie temporaire. Le réseau PostgreSQL doit être interne. Un refus conserve
    valid=False dans main : aucun nettoyage Compose ne sera alors exécuté.
    """
    for name, service in model["services"].items():
        if service.get("ports") or not service["image"].startswith(f"{project}-"):
            raise ValueError(f"Le service {name} publie un port ou partage une image locale")
        # Le navigateur rejoint seulement la boucle locale du web. Un réseau
        # hôte exposerait ses ports même avec une liste « ports » vide.
        expected_mode = "none" if name == "init-local" else None
        if e2e and name == "playwright":
            expected_mode = "service:web"
        if service.get("network_mode") != expected_mode:
            raise ValueError(f"Mode réseau inattendu pour {name}")
        context = service.get("build", {}).get("context")
        if context and not Path(context).resolve().is_relative_to(workspace):
            raise ValueError("Un contexte de construction sort de la copie temporaire")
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
    if e2e:
        if not all(network.get("internal") for network in model["networks"].values()):
            raise ValueError("La pile navigateur doit rester sans accès externe")
        for name in ("web", "mailpit", "playwright"):
            service = model["services"][name]
            # Playwright partage l'interface du web, sans réseau supplémentaire.
            expected = set() if name == "playwright" else {"api"}
            if set(service.get("networks", {})) != expected or service.get("secrets"):
                raise ValueError(f"{name} doit rester isolé de PostgreSQL")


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


def browser_verification_steps() -> tuple[list[str], ...]:
    """Amorcer la base puis laisser Chromium utiliser exclusivement les parcours web.

    Compose reprend le mot de passe éphémère depuis son environnement. Sa
    valeur ne figure ni dans les arguments affichés en cas d'échec ni dans la
    configuration persistante des conteneurs API et Caddy.
    """
    password = ["--env", "CRIN_E2E_ADMIN_PASSWORD"]
    return (
        ["exec", "-T", *password, "api", "python", "-m", "tests.e2e_admin"],
        ["run", "--rm", "--no-deps", "-T", *password, "playwright"],
    )


def main() -> int:
    """Piloter le contrôle complet et retourner un code de succès ou d'échec.

    Une copie et un nom de projet neufs isolent chaque appel. Après validation,
    les images sont construites, les secrets générés et l'API attendue saine.
    Le choix de la suite intervient avant toute construction. Le finally retire
    les seules ressources du projet validé et signale les erreurs de nettoyage.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--e2e",
        type=Path,
        metavar="FRONTEND",
        help="Tester le site avec Playwright à partir du dépôt frontend indiqué.",
    )
    frontend: Path | None = parser.parse_args().e2e
    if frontend is not None and not (frontend / "tests/e2e/playwright.config.ts").is_file():
        parser.error("--e2e attend la racine du dépôt frontend contenant les tests Playwright")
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
                "CRIN_E2E_",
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
        builds = ["db", "db-bootstrap", "api"]
        target = "api"
        if frontend is not None:
            # Ignorer les .env, les dépendances locales et les builds déjà
            # présents. Le Dockerfile recompile la version en cours de travail.
            copy_sources(frontend.resolve(), workspace / "web")
            command.extend(["--file", str(workspace / "compose.e2e.yaml")])
            environment["POSTGRES_DB"] = f"crin_e2e_{namespace.hex}"
            environment["CRIN_E2E_PROXY"] = secrets.token_hex(32)
            builds.extend(["mailpit", "web", "playwright"])
            target = "web"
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
            check_isolation(model, workspace, project, e2e=frontend is not None)
            # Ce drapeau autorise uniquement le nettoyage de ressources dont les
            # noms et chemins viennent d'être contrôlés ; aucune pile locale n'est visée.
            valid = True
            # Les outils et les migrations partagent les images de l'API et de db-bootstrap.
            subprocess.run(
                [*command, "build", "--pull", *builds],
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
                [*command, "up", "--detach", "--wait", "--wait-timeout", "120", target],
                env=environment,
                check=True,
            )
            if frontend is None:
                steps = database_verification_steps(namespace)
            else:
                # Aucun compte administratif préconfiguré dans les images.
                # La valeur naît après les migrations, pour ces deux commandes.
                environment["CRIN_E2E_ADMIN_PASSWORD"] = secrets.token_urlsafe(32)
                steps = browser_verification_steps()
            for arguments in steps:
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
