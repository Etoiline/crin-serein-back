"""Protéger l'isolation des essais CI et l'exclusion des secrets avant toute commande Docker.

Les scénarios s'arrêtent aux décisions de copie et d'isolation, sans démarrer une pile
Docker réelle. Ils vérifient que l'outil refuse les configurations dangereuses avant
qu'un build ou un nettoyage puisse viser des ressources de travail.
"""

from pathlib import Path
from typing import Any

import pytest

from scripts.verify_ci import check_isolation, copy_sources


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
