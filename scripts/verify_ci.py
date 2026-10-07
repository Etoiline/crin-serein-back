"""Vérifier Docker et PostgreSQL dans une copie temporaire, sans utiliser les services locaux."""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import FrameType
from typing import Any


def copy_sources(source: Path, destination: Path) -> None:
    """Copier les fichiers suivis et les ajouts à relire, sans caches ni secrets de la machine."""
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
    """Refuser toute configuration susceptible de réutiliser une ressource locale."""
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


def interrupt(_number: int, _frame: FrameType | None) -> None:
    """Passer par le nettoyage lorsque le runner annule le processus avec SIGTERM."""
    raise KeyboardInterrupt


def main() -> int:
    """Construire les images, tester la pile et supprimer uniquement ses ressources uniques."""
    source = Path(__file__).resolve().parents[1]
    project = f"crin-serein-ci-{uuid.uuid4().hex}"
    # Les variables Compose et PostgreSQL de la machine ne doivent pas modifier les essais.
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COMPOSE_", "POSTGRES_", "API_", "APP_"))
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
            valid = True
            # Les autres services partagent ces trois images aux noms propres à cet essai.
            subprocess.run(
                [*command, "build", "--pull", "db", "db-bootstrap", "api"],
                env=environment,
                check=True,
            )
            # Conserver l'UID hôte pour le nettoyage, avec le groupe 10001 des services Python.
            if sys.platform == "win32":
                user = 10001
            else:
                user = os.getuid()
            subprocess.run(
                [*command, "run", "--rm", "--no-deps", "--user", f"{user}:10001", "init-local"],
                env=environment,
                check=True,
            )
            if os.name == "posix":
                secrets = workspace / ".secrets"
                secrets.chmod(0o750)
                for secret in secrets.iterdir():
                    # La clé de l'autorité ne sert à aucun service et reste privée à l'hôte.
                    secret.chmod(0o600 if secret.name == "postgres_ca.key" else 0o640)
            subprocess.run(
                [*command, "up", "--detach", "--wait", "--wait-timeout", "120", "api"],
                env=environment,
                check=True,
            )
            for arguments in (
                ["run", "--rm", "--no-deps", "migrations", "alembic", "current", "--check-heads"],
                ["run", "--rm", "--no-deps", "migrations", "alembic", "check"],
                ["run", "--rm", "--no-deps", "database-tests"],
            ):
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
