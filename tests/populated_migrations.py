"""Contrôler les données fictives au cours de l'aller-retour Alembic depuis la révision 0016.

Ce module est lancé par verify_ci.py avec le rôle API de la pile isolée. Alembic
s'exécute séparément avec le rôle migrations. La réflexion SQL permet de lire
le schéma réel à chaque étape, y compris avant l'ajout des colonnes de révision.
"""

import argparse
import os
from pathlib import Path
from uuid import UUID, uuid5

import pytest
from sqlalchemy import Connection, MetaData, Table, func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql import Executable

from crin_serein.core.config import Settings
from crin_serein.db.session import create_database_engine
from tests.migration_fixtures import FixtureRows, Row, care_type_id, catalog_rows, fixture_rows

REVISION_TABLES = ("horses", "care_events", "care_reminders", "general_care_reminders")
REVOCATION_INDEX = "ix_auth_sessions_revoked_at"


def load_tables(connection: Connection, fixtures: FixtureRows) -> dict[str, Table]:
    """Charger les colonnes et références réellement accessibles au rôle applicatif."""
    metadata = MetaData(schema="public")
    return {
        name: Table(name, metadata, autoload_with=connection)
        for name in (*fixtures, "care_types", "terms_registry")
    }


def verify_rows(
    connection: Connection, table: Table, expected: list[Row], *, exact_columns: bool
) -> None:
    """Comparer toutes les valeurs historiques, en signalant les champs éventuellement altérés."""
    columns = tuple(expected[0])
    available = set(table.c.keys())
    assert set(columns) <= available, f"Colonnes historiques manquantes dans {table.name}."
    if exact_columns:
        assert set(columns) == available, (
            f"Le témoin doit couvrir toutes les colonnes de {table.name}."
        )
    count = connection.scalar(select(func.count()).select_from(table))
    assert count == len(expected), f"Nombre de lignes inattendu dans {table.name}."

    result = connection.execute(select(*(table.c[name] for name in columns))).mappings()
    actual = {row["id"]: dict(row) for row in result}
    assert set(actual) == {row["id"] for row in expected}, (
        f"Identifiants modifiés dans {table.name}."
    )
    for row in expected:
        changed = [name for name in columns if actual[row["id"]][name] != row[name]]
        assert not changed, f"Valeurs altérées dans {table.name}, ligne {row['id']} : {changed}."


def verify_schema(connection: Connection, tables: dict[str, Table], *, upgraded: bool) -> None:
    """Vérifier la présence ou le retrait des révisions et de l'index ajouté en 0019."""
    for name in REVISION_TABLES:
        column = tables[name].c.get("revision")
        if upgraded:
            assert column is not None and not column.nullable, (
                f"Révision obligatoire absente de {name}."
            )
        else:
            assert column is None, f"La révision doit être retirée de {name} au retour en 0016."

    indexes = {
        index["name"]: index
        for index in inspect(connection).get_indexes("auth_sessions", schema="public")
    }
    if upgraded:
        assert REVOCATION_INDEX in indexes, "L'index de purge des révocations est absent."
        index = indexes[REVOCATION_INDEX]
        assert index["column_names"] == ["revoked_at", "id"] and not index["unique"]
        predicate = str(index.get("dialect_options", {}).get("postgresql_where", ""))
        normalised = " ".join(predicate.replace("(", "").replace(")", "").lower().split())
        assert normalised == "revoked_at is not null", (
            "Le filtre de l'index ne correspond pas aux révocations."
        )
    else:
        assert REVOCATION_INDEX not in indexes, "L'index doit être retiré au retour en 0016."


def verify_contents(
    connection: Connection, tables: dict[str, Table], fixtures: FixtureRows, *, upgraded: bool
) -> None:
    """Vérifier les données, leurs références et les UUID de révision issus des identifiants."""
    verify_schema(connection, tables, upgraded=upgraded)
    for name, rows in fixtures.items():
        expected = (
            [row | {"revision": row["id"]} for row in rows]
            if upgraded and name in REVISION_TABLES
            else rows
        )
        verify_rows(connection, tables[name], expected, exact_columns=not upgraded)
    verify_rows(connection, tables["care_types"], catalog_rows(), exact_columns=not upgraded)
    verify_rows(
        connection,
        tables["terms_registry"],
        [{"id": 1, "publication_count": 1}],
        exact_columns=not upgraded,
    )


def seed(connection: Connection, tables: dict[str, Table], fixtures: FixtureRows) -> None:
    """Peupler le schéma historique après avoir confirmé que les tables d'essai sont vides."""
    verify_schema(connection, tables, upgraded=False)
    for name in fixtures:
        assert connection.scalar(select(func.count()).select_from(tables[name])) == 0, (
            f"Table d'essai non vide : {name}."
        )
    verify_rows(connection, tables["care_types"], catalog_rows(), exact_columns=True)
    verify_rows(
        connection,
        tables["terms_registry"],
        [{"id": 1, "publication_count": 0}],
        exact_columns=True,
    )

    for name, rows in fixtures.items():
        connection.execute(tables[name].insert(), rows)
    connection.execute(
        tables["terms_registry"]
        .update()
        .where(tables["terms_registry"].c.id == 1)
        .values(publication_count=1)
    )
    verify_contents(connection, tables, fixtures, upgraded=False)


def expect_violation(
    connection: Connection,
    statement: Executable,
    sqlstate: str | tuple[str, ...],
    constraint: str | None = None,
) -> None:
    """Exercer une vraie contrainte PostgreSQL et annuler l'essai dans un point de sauvegarde."""
    with pytest.raises(IntegrityError) as failure, connection.begin_nested():
        connection.execute(statement)
    expected = (sqlstate,) if isinstance(sqlstate, str) else sqlstate
    actual = getattr(failure.value.orig, "sqlstate", None)
    assert actual in expected, f"SQLSTATE {actual}, attendu parmi {expected}."
    if constraint is not None:
        actual_constraint = getattr(
            getattr(failure.value.orig, "diag", None), "constraint_name", None
        )
        assert actual_constraint == constraint, (
            f"Contrainte {actual_constraint}, attendue : {constraint}."
        )


def verify_constraints(
    connection: Connection, tables: dict[str, Table], fixtures: FixtureRows, namespace: UUID
) -> None:
    """Confirmer que les contraintes restent effectives sur les données du schéma migré."""
    for name in REVISION_TABLES:
        table = tables[name]
        expect_violation(
            connection,
            table.update().where(table.c.id == fixtures[name][0]["id"]).values(revision=None),
            "23502",
        )

    # Deux modes peuvent cohabiter pour un cheval et un type, mais pas deux règles automatiques.
    automatic = next(row for row in fixtures["care_reminders"] if row["automatic"] is True)
    for name, row, constraint in (
        ("care_reminders", automatic, "uq_care_reminders_automatic"),
        (
            "general_care_reminders",
            fixtures["general_care_reminders"][0],
            "uq_general_care_reminders_owner_type",
        ),
    ):
        duplicate = uuid5(namespace, f"duplicate-{name}")
        expect_violation(
            connection,
            tables[name].insert().values(row | {"id": duplicate, "revision": duplicate}),
            "23505",
            constraint,
        )

    horses = tables["horses"]
    care = tables["care_events"]
    users = tables["users"]
    types = tables["care_types"]
    expect_violation(
        connection,
        horses.update()
        .where(horses.c.id == fixtures["horses"][0]["id"])
        .values(photo_version=None),
        "23514",
        "ck_horses_photo_pair",
    )
    expect_violation(
        connection,
        care.update().where(care.c.id == fixtures["care_events"][0]["id"]).values(price=-1),
        "23514",
        "ck_care_events_price_range",
    )
    # Selon la version de PostgreSQL, RESTRICT signale une violation dédiée ou de référence.
    restrict_states = ("23001", "23503")
    expect_violation(
        connection,
        users.delete().where(users.c.id == fixtures["users"][0]["id"]),
        restrict_states,
        "horses_owner_id_fkey",
    )
    expect_violation(
        connection,
        types.delete().where(types.c.id == care_type_id("cure")),
        restrict_states,
        "care_events_care_type_id_fkey",
    )


def cleanup(connection: Connection, tables: dict[str, Table], fixtures: FixtureRows) -> None:
    """Retirer les témoins identifiés et vérifier les cascades avant les autres tests PostgreSQL."""
    for name in ("horses", "users", "terms_versions"):
        table = tables[name]
        connection.execute(
            table.delete().where(table.c.id.in_([row["id"] for row in fixtures[name]]))
        )
    # La session anonyme n'a pas de propriétaire qui puisse entraîner sa suppression en cascade.
    sessions = tables["auth_sessions"]
    anonymous_ids = [row["id"] for row in fixtures["auth_sessions"] if row["user_id"] is None]
    connection.execute(sessions.delete().where(sessions.c.id.in_(anonymous_ids)))
    registry = tables["terms_registry"]
    connection.execute(registry.update().where(registry.c.id == 1).values(publication_count=0))
    for name in fixtures:
        assert connection.scalar(select(func.count()).select_from(tables[name])) == 0, (
            f"Résidus du scénario dans {name}."
        )
    verify_rows(connection, tables["care_types"], catalog_rows(), exact_columns=False)
    verify_rows(connection, registry, [{"id": 1, "publication_count": 0}], exact_columns=False)


def main() -> None:
    """Exécuter une seule phase depuis le conteneur de tests de la copie CI isolée."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("namespace", type=UUID)
    parser.add_argument("phase", choices=("seed", "upgraded", "baseline", "final"))
    args = parser.parse_args()
    if os.environ.get("CRIN_CI_POPULATED_MIGRATIONS") != "1":
        parser.error("Ce scénario doit être lancé par scripts/verify_ci.py dans sa pile isolée.")

    settings = Settings(
        _env_file=None,
        postgres_user=os.environ["POSTGRES_APP_USER"],
        postgres_password_file=Path("/run/secrets/postgres_app_password"),
    )
    engine = create_database_engine(settings)
    fixtures = fixture_rows(args.namespace)
    try:
        with engine.begin() as connection:
            tables = load_tables(connection, fixtures)
            if args.phase == "seed":
                seed(connection, tables, fixtures)
            else:
                upgraded = args.phase != "baseline"
                verify_contents(connection, tables, fixtures, upgraded=upgraded)
                if upgraded:
                    verify_constraints(connection, tables, fixtures, args.namespace)
                if args.phase == "final":
                    cleanup(connection, tables, fixtures)
        count = sum(map(len, fixtures.values()))
        print(f"Migration peuplée ({args.phase}) : {count} lignes fictives contrôlées.", flush=True)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
