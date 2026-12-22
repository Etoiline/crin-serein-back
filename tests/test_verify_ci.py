"""Protéger l'isolation des essais CI et l'exclusion des secrets avant toute commande Docker.

Les scénarios contrôlent la copie, l'isolation et l'ordre des migrations sans démarrer
une pile Docker réelle. Ils protègent les ressources de travail et la présence des
vérifications des données peuplées à chaque étape prévue.
"""

from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest
from pydantic import SecretStr

from crin_serein.core.config import Settings
from scripts.verify_ci import (
    browser_verification_steps,
    check_isolation,
    copy_sources,
    database_verification_steps,
)
from tests import e2e_admin


def test_copy_sources_excludes_local_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Même un secret accidentellement suivi par Git ne doit pas entrer dans la copie d'essai."""
    source = tmp_path / "source"
    destination = tmp_path / "copy"
    source.mkdir()
    names = (".env", ".env.production", ".secrets/password", ".env.example", "src/new.py")
    for name in names:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("contenu de test", encoding="utf-8")

    def listed_files(*_args: Any, **_kwargs: Any) -> bytes:
        """Simuler aussi les ajouts non commités, pour permettre la vérification avant revue."""
        return "\0".join(names).encode("utf-8")

    monkeypatch.setattr("scripts.verify_ci.subprocess.check_output", listed_files)
    copy_sources(source, destination)
    assert sorted(
        str(path.relative_to(destination)).replace("\\", "/")
        for path in destination.rglob("*")
        if path.is_file()
    ) == [
        ".env.example",
        "src/new.py",
    ]


@pytest.fixture
def ci_model(tmp_path: Path) -> dict[str, Any]:
    """Décrire les seuls noms et chemins autorisés pour un projet temporaire fictif."""
    return {
        "services": {"api": {"image": "crin-serein-ci-test-development:ci"}},
        "networks": {"database": {"name": "crin-serein-ci-test_database", "internal": True}},
        "volumes": {"postgres_data": {"name": "crin-serein-ci-test_postgres_data"}},
        "secrets": {"password": {"file": str(tmp_path / ".secrets/password")}},
    }


@pytest.mark.parametrize("hazard", ["port", "image", "volume", "network", "bind", "secret"])
def test_check_isolation_rejects_local_resources(
    ci_model: dict[str, Any], tmp_path: Path, hazard: str
) -> None:
    """Refuser les collisions et accès à l'hôte qui rendraient le nettoyage dangereux."""
    check_isolation(ci_model, tmp_path, "crin-serein-ci-test")
    if hazard == "port":
        ci_model["services"]["api"]["ports"] = [{"published": "8001", "target": 8000}]
    elif hazard == "image":
        ci_model["services"]["api"]["image"] = "crin-serein-api"
    elif hazard == "volume":
        ci_model["volumes"]["postgres_data"]["name"] = "crin-serein_postgres_data"
    elif hazard == "network":
        ci_model["networks"]["database"]["external"] = True
    elif hazard == "bind":
        ci_model["services"]["api"]["volumes"] = [{"type": "bind", "source": str(tmp_path.parent)}]
    else:
        ci_model["secrets"]["password"]["file"] = str(tmp_path.parent / ".secrets/password")
    with pytest.raises(ValueError):
        check_isolation(ci_model, tmp_path, "crin-serein-ci-test")


@pytest.mark.parametrize("hazard", ["host", "egress", "database", "secret", "context", "mail_port"])
def test_browser_isolation(ci_model: dict[str, Any], tmp_path: Path, hazard: str) -> None:
    """Interdire les accès à l'hôte et les secrets SQL, même avec la pile web activée."""
    project = "crin-serein-ci-test"
    ci_model["networks"]["api"] = {"name": f"{project}_api", "internal": True}
    services = ci_model["services"]
    for name in ("web", "mailpit"):
        services[name] = {"image": f"{project}-{name}:ci", "networks": {"api": None}}
    services["playwright"] = {
        "image": f"{project}-playwright:ci",
        "network_mode": "service:web",
        "build": {"context": str(tmp_path / "web")},
    }
    check_isolation(ci_model, tmp_path, project, e2e=True)
    if hazard == "host":
        services["playwright"]["network_mode"] = "host"
    elif hazard == "egress":
        ci_model["networks"]["api"]["internal"] = False
    elif hazard == "database":
        services["web"]["networks"]["database"] = None
    elif hazard == "secret":
        services["playwright"]["secrets"] = [{"source": "password"}]
    elif hazard == "context":
        services["web"]["build"] = {"context": str(tmp_path.parent)}
    else:
        services["mailpit"]["ports"] = [{"target": 8025, "published": "8026"}]
    with pytest.raises(ValueError):
        check_isolation(ci_model, tmp_path, project, e2e=True)


def test_browser_steps_keep_password_out_of_command_line() -> None:
    """Ne pas transmettre le secret en clair à Docker ni lancer de retour de migration."""
    admin, browser = browser_verification_steps()
    assert admin == [
        "exec",
        "-T",
        "--env",
        "CRIN_E2E_ADMIN_PASSWORD",
        "api",
        "python",
        "-m",
        "tests.e2e_admin",
    ]
    assert browser == [
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--env",
        "CRIN_E2E_ADMIN_PASSWORD",
        "playwright",
    ]


def test_browser_admin_refuses_development_database(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un lancement contre la base habituelle doit échouer avant toute connexion SQL."""
    monkeypatch.setenv("CRIN_E2E_ADMIN_PASSWORD", "fictif")
    local = settings.model_copy(
        update={
            "postgres_host": "db",
            "postgres_db": "crin_serein",
            "email_mode": "local",
            "trusted_proxy_secret": SecretStr("x" * 32),
        }
    )
    with (
        patch.object(e2e_admin, "Settings", return_value=local),
        patch.object(e2e_admin, "create_database_engine") as connect,
        pytest.raises(ValueError, match="pile temporaire"),
    ):
        e2e_admin.main()
    connect.assert_not_called()


def test_database_checks_seed_old_schema_and_verify_each_transition() -> None:
    """Exiger les témoins avant la montée, leur relecture et leur retrait final."""
    namespace = UUID("00000000-0000-4000-8000-000000000123")
    steps = database_verification_steps(namespace)
    actions = []
    for step in steps:
        if "alembic" in step:
            assert step[:5] == ["run", "--rm", "--no-deps", "migrations", "alembic"]
            actions.append(" ".join(step[5:]))
        elif "tests.populated_migrations" in step:
            assert "CRIN_CI_POPULATED_MIGRATIONS=1" in step and step[-2] == str(namespace)
            assert "database-tests" in step
            actions.append(step[-1])
        else:
            actions.append(" ".join(step))

    assert actions == [
        "current --check-heads",
        "check",
        "stop api",
        "downgrade 0001_initialize_backend",
        "upgrade 0016_horse_sex_length",
        "seed",
        "upgrade head",
        "check",
        "upgraded",
        "downgrade 0016_horse_sex_length",
        "baseline",
        "upgrade head",
        "current --check-heads",
        "check",
        "final",
        "run --rm --no-deps database-tests",
    ]
